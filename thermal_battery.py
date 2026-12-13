"""Thermal Battery - AppDaemon app (Black Diamond Lodge / Sun Peaks).

Uses the radiant floor slabs as a thermal battery while the house is in AWAY
mode: each day it "charges" every zone with a heat budget during the warmest
(most efficient, highest-COP) part of the afternoon, and lets the slab carry
the house through the night. The zone thermostats stay at the away setpoint
(e.g. 12 C) the rest of the time and act as the fail-safe backstop.

The model is deliberately simple and *learns* one number per zone:

    budget[zone] = k[zone] * forecast heating-degree-hours (next 24 h)

Heat is measured as integral(radiant_supply - zone_return) dt [C*min] while
that zone is calling (zone pumps are fixed speed, so this is proportional to
energy). Only valid while the zone's own pump runs (shared manifold), and the
first few minutes of each call (pipe flush) are skipped.

Every morning at ``grade_time`` the past 24 h cycle is graded:

    * heat the backstop had to add on its own ("unplanned") => under-charged
    * overnight low well above target with no backstop heat => over-charged
    needed = delivered + unplanned (shrunk on overshoot)
    k_obs  = needed / actual_HDH
    k     += alpha * (k_obs - k)        (clamped per day, bounded)

Afternoon sun spikes are ignored on purpose - only the night-to-morning low and
the backstop heat matter. In ``dry_run`` the app never touches a setpoint but
still learns ``k`` from the backstop-only heat, which bootstraps the model.

Failure handling ("scream"): stale/failed weather, stale sensors, failed
setpoint restores and failed plans raise an HA persistent notification, an
MQTT ``problem`` binary_sensor and ERROR-level logs, and are cleared on
recovery.
"""

import datetime as dt
import json
import math
import os
import sqlite3
import threading
import time
from zoneinfo import ZoneInfo

import appdaemon.plugins.hass.hassapi as hass
import requests

import tb_model
import tb_plan
import tb_slab

try:
    import paho.mqtt.client as mqtt
except ImportError:  # pragma: no cover
    mqtt = None


OPEN_METEO_URL = "https://api.open-meteo.com/v1/forecast"
SP_TOL = 0.3  # setpoint comparison tolerance (C)
START_TRIES = 3  # charge/probe setpoint writes before giving up on a start
# Our away_setpoint write counts as applied once the zone reads it this
# long after the write (AppDaemon clock only; no HA timestamps).
CONFIRM_S = 60
# A restore owed after a write is kept this long while the zone reads
# away_setpoint, so a late charge write that lands is caught (orphan reset).
LATE_WRITE_S = 1800
# An unresolved restore logs a warning after this (it keeps its load slot).
RESTORE_WARN_S = 1800
TANK_TOL = 0.25  # tank target read-back tolerance (C)
TANK_RETRY_S = 300  # re-send an unconfirmed tank target write after this
LAG_UNITS = ("min",)  # backup lag units we understand (HBX reports min)
# hass_hbxcontrols >= 2.7.0: the tank target's polled snapshot
SNAPSHOT_ATTRS = ("polled_target", "hot_tank_min_temp", "hot_tank_max_temp",
                  "data_acquired_at", "last_target_write", "target_write_seq")
WRITE_KINDS = ("target", "min", "max")
# Bump when the slab model's units/inputs change: older fits refit at start.
SLAB_FIT_VERSION = 2


def _num(v):
    try:
        f = float(v)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(f):  # NaN / inf
        return None
    return f


def _fmt_c(v):
    return "?" if v is None else "%.1f\u00b0C" % v


def _hhmm(s):
    return dt.datetime.strptime(str(s).strip(), "%H:%M").time()


def _writes(v):
    """last_target_write -> {kind: {seq, at, value, ok}} for well-formed
    records only (a malformed one is treated as absent)."""
    out = {}
    if not isinstance(v, dict):
        return out
    for k in WRITE_KINDS:
        w = v.get(k)
        if not isinstance(w, dict):
            continue
        seq = _seq(w.get("seq"))
        ok = w.get("ok")
        if seq is None or ok not in (True, False, None):
            continue
        out[k] = {"seq": seq, "at": _parse_iso(w.get("written_at")),
                  "value": _num(w.get("value")), "ok": ok}
    return out


def _relay_run(v):
    """Persisted relay not-both run [first_acq, last_acq, samples] or
    None (anything else, e.g. an older format, = no run)."""
    if not isinstance(v, (list, tuple)) or len(v) != 3:
        return None
    a, b, n = _num(v[0]), _num(v[1]), _seq(v[2])
    if a is None or b is None or n is None or b < a:
        return None
    return [a, b, n]


def _seq(v):
    """A write counter: a non-negative int, else None."""
    if isinstance(v, bool):
        return None
    try:
        f = float(v)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(f) or f < 0 or f != int(f):
        return None
    return int(f)


def _parse_iso(v):
    if not v:
        return None
    try:
        return dt.datetime.fromisoformat(str(v).replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


class ThermalBattery(hass.Hass):
    _has_excluded = False   # decisions.excluded exists (set at start)
    _tb = None              # tank boost state (kv tank_boost)
    _reconcile_pending = False  # unowned-boost check not done yet
    _ha_down = False        # AppDaemon's HA link is down (plugin_stopped)
    _mm_since = None        # HBX relays on while the pumps aren't, since
    _last_cmd = None        # zone -> our last setpoint write (kv last_cmd)
    _unowned_set = None     # zones pushed for an unjournaled 22 (kv)
    _mqtt_dirty = False     # MQTT (re)connected: republish on the next tick
    # Zone control runs under this lock, whichever thread AppDaemon uses
    # for a callback (pin_app isn't enforced here).
    _ctl = threading.RLock()
    # The tank boost/restore has its own lock: a protective tank restore
    # must never wait behind a slow zone tick.
    _tank_lock = threading.RLock()

    # ================================================================ setup ==
    def initialize(self):
        a = self.args
        self.tz = ZoneInfo(str(a.get("timezone", "America/Vancouver")))
        self.dry_run = bool(a.get("dry_run", True))
        # Zones that charge for real even while dry_run is on (staged rollout).
        self.live_zones = set(a.get("live_zones") or [])

        self.away_entity = a["away_entity"]
        self.away_state = str(a.get("away_state", "on"))
        self.backup_entity = a.get("backup_entity")
        self.supply_entity = a["radiant_supply_entity"]

        self.away_setpoint = float(a.get("away_setpoint", 12.0))
        self.charge_setpoint = float(a.get("charge_setpoint", 22.0))
        self.target_low = float(a.get("target_low", self.away_setpoint + 0.5))
        self.overshoot_deadband = float(a.get("overshoot_deadband_c", 0.5))
        self.overshoot_frac_per_c = float(a.get("overshoot_frac_per_c", 0.15))
        self.unplanned_eps = float(a.get("unplanned_eps", 20.0))
        self.unplanned_min_eps = float(a.get("unplanned_min_eps", 10.0))
        self.hdh_base = float(a.get("hdh_base_c", 15.0))

        self.grade_time = _hhmm(a.get("grade_time", "09:00"))
        # Backstop calls running at grade_time (or starting within the
        # grace after it) belong to the night that is ending: grading waits
        # for them to finish so their heat is booked to that cycle.
        self.carry_grace_min = float(a.get("carry_grace_min", 30))
        # Probe runs: a short call per zone before the charging window so
        # the return dip reads every slab (incl. dry_run zones) each day.
        pr = a.get("probe") or {}
        self.probe_enabled = bool(pr.get("enabled", False))
        # A probe ends after_front_min after the return rises FRONT_RISE_C
        # above its dip (hot front back = slab water read); max_minutes is
        # only a safeguard.
        self.probe_max_min = float(pr.get("max_minutes", 20))
        self.probe_after_front_min = float(pr.get("after_front_min", 2))
        self.probe_lead_min = float(pr.get("lead_min", 45))
        self.probe_recent_min = float(pr.get("recent_call_min", 90))
        self.carry_max_min = float(a.get("carry_max_min", 240))
        self.night_start = _hhmm(a.get("night_start", "22:00"))
        self.window_earliest = _hhmm(a.get("window_earliest", "11:00"))
        self.window_latest = _hhmm(a.get("window_latest", "19:00"))
        self.window_hours = int(a.get("window_hours", 5))
        self.window_max_hours = int(a.get("window_max_hours",
                                          self.window_hours))
        window_span = (self.window_latest.hour * 60
                       + self.window_latest.minute
                       - self.window_earliest.hour * 60
                       - self.window_earliest.minute) / 60.0
        if not 0 < self.window_hours <= self.window_max_hours <= window_span:
            raise ValueError("charging window hours exceed configured bounds")
        self.min_session_min = float(a.get("min_session_min", 30))
        self.max_load = float(a.get("max_load", 3))
        self.flush_min = float(a.get("flush_min", 8))
        self.backup_cooldown_min = float(a.get("backup_cooldown_min", 20))
        # Tank boost: while a live zone charges and the slab model said it
        # can't get its full charge at normal tank temperature, raise the
        # tank target (stepping, never more than max_ahead_c above the tank,
        # so the backup's differential can't trip). Restored afterwards.
        tb = a.get("tank_boost") or {}
        self.boost_entity = tb.get("target_entity")
        self.boost_tank_entity = tb.get("tank_entity")
        self.boost_enabled = bool(tb.get("enabled", False)
                                  and self.boost_entity
                                  and self.boost_tank_entity)
        self.boost_temp = float(tb.get("temp", 35.0))
        self.boost_normal = float(tb.get("normal", 27.8))
        self.boost_ahead = float(tb.get("max_ahead_c", 6.0))
        # The ECO-0600 fires the electric backup when its backup lag runs
        # out with the 2nd HP stage still on (tank short of target). A boost
        # keeps the stages running, so it must be over - restore sent, then
        # re-sent every 5 min - restore_margin_min before the lag can expire.
        # The lag runs from the call of the second HP: timed from the
        # moment both Arctic units' water pumps are on (hass-macon, local
        # push), less stage_start_delay_min for the pump following the
        # call. The HBX stage relays (cloud) are only a cross-check that
        # can make the start earlier. No boost while the stage, its start
        # or the lag can't be trusted.
        self.stage_pumps = list(tb.get("stage_pumps") or [])
        self.stage_links = list(tb.get("stage_links") or [])
        # the relays are read from the tank-target entity's polled_relays
        # (one HBX poll, with its data_acquired_at); stage_relays (the
        # binary sensors, published apart) are only an extra earlier bound
        self.stage_relays = list(tb.get("stage_relays") or [])
        self.stage_relay_keys = list(
            tb.get("stage_relay_keys") or ["stage_1", "stage_2"])
        self.stage_delay_s = float(tb.get("stage_start_delay_min", 5)) * 60
        # a pumps-off spell shorter than this doesn't reset the stage start
        self.stage_off_confirm_s = float(tb.get("stage_off_confirm_s", 60))
        # HBX relays both on while the pumps aren't for longer -> no boost
        self.stage_mismatch_s = float(tb.get("stage_mismatch_s", 120))
        self.lag_entity = tb.get("lag_entity")
        self.restore_margin_s = float(tb.get("restore_margin_min", 15)) * 60
        # A restore only counts once the target reads normal this long
        # after the last write: the HBX integration shows a written value
        # for max(2 x scan, 120 s) before the controller's own value, and a
        # raise still in flight can land after a restore.
        self.restore_settle_s = float(tb.get("restore_settle_min", 15)) * 60
        # HBX cloud poll interval. The target entity carries when its polled
        # snapshot was acquired (data_acquired_at); an HBX reading only
        # counts as current when that is <= 2 polls old.
        self.hbx_poll_s = float(tb.get("hbx_poll_s", 60))
        # how long the integration shows a written value before the
        # controller's own (optimistic override)
        self.hbx_ttl_s = max(2 * self.hbx_poll_s, 120.0)
        # Alert (once) when the target still isn't normal this long into a
        # restore, or isn't confirmed this long after settle.
        self.restore_alert_s = float(tb.get("restore_alert_min", 10)) * 60
        self.override_grace_s = float(a.get("override_grace_s", 120))
        # A live zone left at charge_setpoint by our own write, with no
        # session or restore running, is put back after this long.
        self.orphan_reset_s = float(a.get("orphan_reset_min", 5)) * 60

        self.learn_alpha = float(a.get("learn_alpha", 0.3))
        self.max_step_frac = float(a.get("max_step_frac", 0.25))
        self.min_learn_hdh = float(a.get("min_learn_hdh", 10.0))
        self.min_sample_coverage = float(a.get("min_sample_coverage", 0.5))

        self.tick_s = int(a.get("tick_s", 30))
        self.sample_s = int(a.get("sample_s", 60))
        self.sensor_stale_min = float(a.get("sensor_stale_min", 10))
        self.retention_days = int(a.get("retention_days", 120))

        w = a.get("weather", {}) or {}
        self.lat = float(w.get("latitude", 50.8846))
        self.lon = float(w.get("longitude", -119.8633))
        self.elev = w.get("elevation", 1353)
        self.weather_model = w.get("model")
        self.weather_refresh_min = float(w.get("refresh_min", 30))
        self.weather_stale_h = float(w.get("stale_hours", 3))
        # Sun on the glass: irradiance on a vertical plane facing the main
        # windows (compass bearing; Open-Meteo wants 0=S, -90=E, +90=W).
        self.solar_azimuth = float(w.get("window_azimuth", 202.5)) - 180.0
        self.solar_tilt = float(w.get("window_tilt", 90))

        self.notify_services = list(a.get("notify_services", []) or [])
        self.lux_entity = a.get("lux_entity")
        # Outdoor probes; the coldest valid reading is used (sun or housing
        # mass only ever reads warm).
        self.outdoor_entities = list(a.get("outdoor_entities", []) or [])
        self.min_outdoor_cov = float(a.get("min_outdoor_coverage", 0.9))
        # Above this shortwave (W/m2) the probes read sun-warmed, so measured
        # HDH uses Open-Meteo's analysis for that hour instead.
        self.sunny_sw = float(a.get("outdoor_sunny_sw", 100))

        # Shadow predictor (logs predicted vs actual morning lows; does not
        # affect the plan).
        p = a.get("predict", {}) or {}
        self.predict_enabled = bool(p.get("enabled", True))
        self.predict_times = [_hhmm(x) for x in (p.get("times") or [
            "12:00", "15:00", "18:00"])]
        self.predict_train_days = float(p.get("train_days", 21))
        self.predict_min_days = float(p.get("min_train_days", 3))
        self.predict_lambda = float(p.get("ridge_lambda", 0.05))
        # Weight of the model vs last night's low in the logged prediction
        # (1 = model only). Last night's low ignores the weather, so it lags
        # whenever a night is colder or warmer than the one before.
        self.predict_blend = min(1.0, max(0.0, float(p.get("blend", 1.0))))
        self.morning_hours = float(p.get("morning_hours", 6))
        # Second shadow predictor: two-node air + slab model with a Kalman
        # filter (tb_slab). Refit daily in a background thread.
        self.slab_enabled = bool(p.get("slab", True))
        # Slab charges aim for target_low + a per-zone margin: the
        # `quantile` of how optimistic the model's hindcasts were
        # (hind_low - actual_low) over the last `days`.
        m = a.get("margin", {}) or {}
        self.margin_quantile = float(m.get("quantile", 0.9))
        self.margin_days = float(m.get("days", 7))
        self.margin_min_n = int(m.get("min_n", 5))
        self.margin_default = float(m.get("default_c", 0.5))
        self.margin_max = float(m.get("max_c", 1.0))
        # Nights the model wasn't predicting (home mode, manual setpoints,
        # overrides, partial cycles, missing samples, or home mode within
        # home_settle_h before the decision) don't count towards the margin.
        self.margin_settle_h = float(m.get("home_settle_h", 48))
        # Live zones charge what the slab model says they need (re-decided
        # every `slab_replan_min` in the window); the k budget is only the
        # fallback when a zone has no usable slab decision. A need below
        # `min_charge` C*min isn't worth a call.
        self.slab_replan_min = float(a.get("slab_replan_min", 30))
        self.min_charge = float(a.get("min_charge", 20.0))
        self._slab_params = {}
        self._slab_busy = False
        # Push via another HA instance's REST API (e.g. the home HA that has
        # the phone's mobile_app): [{url, token, service}]
        self.remote_notify = [r for r in (a.get("remote_notify") or [])
                              if r.get("url") and r.get("token")
                              and r.get("service")]
        # Push when a zone starts/stops calling for heat. hvac_action can
        # flicker, so a change must hold for heat_notify_debounce_s.
        self.heat_notify = bool(a.get("heat_notify", True))
        self.heat_notify_debounce_s = float(
            a.get("heat_notify_debounce_s", 90))
        self._heat = {}
        self._last_outdoor = None

        self.zones = []
        for i, z in enumerate(a.get("zones", [])):
            self.zones.append({
                "name": str(z["name"]),
                "climate": z["climate"],
                "return_entity": z["return_entity"],
                "floor_entities": list(z.get("floor_entities", []) or []),
                "covers": list(z.get("covers", []) or []),
                "k_init": float(z.get("k_init", 2.0)),
                "k_min": float(z.get("k_min", 0.0)),
                "k_max": float(z.get("k_max", 50.0)),
                "max_run_min": float(z.get("max_run_min",
                                             self.window_max_hours * 60)),
                "load": float(z.get("load", 1)),
                "max_budget": float(z.get("max_budget", 5000)),
                "priority": int(z.get("priority", i)),
                # thermostat reports whole degF (coarser air reading)
                "air_coarse": bool(z.get("air_coarse", False)),
            })
        self.zones.sort(key=lambda z: z["priority"])
        self.zmap = {z["name"]: z for z in self.zones}

        # --- persistence --------------------------------------------------
        self.db_path = str(a.get("db_path") or os.path.join(
            os.path.dirname(os.path.abspath(__file__)), "thermal_battery.db"))
        self._db_lock = threading.Lock()
        self._db = sqlite3.connect(self.db_path, check_same_thread=False)
        self._problems = {}
        self._pending = {}
        self._t_start = self._time()
        # A problem must persist this long before it alerts, longer just
        # after startup (e.g. HA restart: ESPHome sensors reconnect late).
        self.problem_confirm_s = float(a.get("problem_confirm_s", 120))
        self.startup_grace_s = float(a.get("startup_grace_s", 300))
        # ECO-0600 first: a tank target we (may have) left raised goes back
        # before any planning, weather, grading or migration work.
        self._init_kv()
        self._tb = self._tb_load()
        try:
            self._tank_reconcile(self._time())
        except Exception as exc:  # noqa: BLE001
            self.log("tank reconcile failed: %s" % exc, level="ERROR")
        # Its own callback, registered before any optional startup work, so
        # nothing below (or a failing tick) can stop a restore.
        self.run_every(self._tank_tick, "now+5", self.tick_s)
        try:
            self._stage_listen()
        except Exception as exc:  # noqa: BLE001
            self.log("stage tracking setup failed: %s" % exc, level="ERROR")
        self._init_db()
        self._has_excluded = False
        try:
            self._migrate_margin()
        except Exception as exc:  # noqa: BLE001
            self.log("margin migration failed: %s" % exc, level="ERROR")

        self.k = self._load_k()
        self.live = self._kv_get("live")
        self.pending_grade = self._kv_get("pending_grade")
        self._slab_params = self._kv_get("slab_params") or {}
        self.weather_ok_ts = (self._kv_get("weather_ok_ts") or 0)
        self._last_tick = None
        self._last_sample = 0
        self._backup_clear_since = None
        self._backup_seen_on = None
        self._started = False

        # --- MQTT ---------------------------------------------------------
        self.mqtt_enabled = bool(a.get("mqtt_enabled", False))
        self.mqtt_host = str(a.get("mqtt_host", ""))
        self.mqtt_port = int(a.get("mqtt_port", 1883))
        self.mqtt_user = a.get("mqtt_username")
        self.mqtt_pass = a.get("mqtt_password")
        self.mqtt_prefix = str(a.get("mqtt_discovery_prefix", "homeassistant"))
        self.mqtt_base = "thermal_battery"
        self.mqtt_avail = self.mqtt_base + "/availability"
        self._mqtt = None
        if self.mqtt_enabled:
            self._mqtt_init()

        self.log("ThermalBattery start: dry_run=%s live=%s zones=%s k=%s" % (
            self.dry_run, sorted(self.live_zones), [z["name"] for z in self.zones],
            {n: round(v, 3) for n, v in self.k.items()}))

        with self._ctl:
            try:
                self._refresh_weather({})
                self._startup_cycle()
            except Exception as exc:  # noqa: BLE001
                self.log("startup planning failed: %s" % exc, level="ERROR")
            self._recover_stuck_setpoints()
            self._started = True
        if self.slab_enabled:
            stale = [z["name"] for z in self.zones
                     if (self._slab_params.get(z["name"]) or {}).get("v")
                     != SLAB_FIT_VERSION
                     or time.time() - (self._slab_params.get(z["name"])
                                       or {}).get("ts", 0) > 20 * 3600]
            if stale:
                self._slab_refit_async()

        self.run_every(self._tick, "now+5", self.tick_s)
        self.run_every(self._refresh_weather, "now+%d" % int(
            self.weather_refresh_min * 60), int(self.weather_refresh_min * 60))
        self.run_daily(self._on_grade_time, self.grade_time)
        for t in self.predict_times:
            self.run_daily(self._on_predict_time, t)
        self.run_every(self._watchdog, "now+60", 300)
        self.listen_event(self._on_test_notify, "thermal_battery_test_notify")

    def terminate(self):
        with self._tank_lock:
            self._terminate_tank()
        with self._ctl:
            self._terminate()

    def _terminate_tank(self):
        try:
            if (self._tb or {}).get("owe"):
                # Dispatch only: the debt stays persisted and the next
                # start confirms (or retries) it.
                self._terminate_restore(self._time())
        except Exception as exc:  # noqa: BLE001
            self.log("terminate tank restore failed: %s" % exc, level="ERROR")

    def _terminate(self):
        try:
            if self.live:
                for name, zs in self.live["zones"].items():
                    if zs.get("session"):
                        self._end_session(name, "terminate", restore=True,
                                          done=False)
                self._save_live()
        except Exception as exc:  # noqa: BLE001
            self.log("terminate restore failed: %s" % exc, level="ERROR")
        if self._mqtt:
            try:
                self._mqtt.publish(self.mqtt_avail, "offline", qos=1, retain=True)
                self._mqtt.loop_stop()
                self._mqtt.disconnect()
            except Exception:  # noqa: BLE001
                pass

    # ================================================================== db ==
    def _init_db(self):
        with self._db_lock:
            c = self._db
            c.execute("PRAGMA journal_mode=WAL")
            c.execute("CREATE TABLE IF NOT EXISTS kv (key TEXT PRIMARY KEY,"
                      " value TEXT)")
            c.execute("CREATE TABLE IF NOT EXISTS k_values (zone TEXT PRIMARY"
                      " KEY, k REAL, updated TEXT)")
            c.execute("CREATE TABLE IF NOT EXISTS weather_hourly (hour_ts"
                      " INTEGER PRIMARY KEY, temp REAL, cloud REAL, sw REAL,"
                      " fetched_ts INTEGER)")
            c.execute("CREATE TABLE IF NOT EXISTS samples (ts INTEGER, zone"
                      " TEXT, air REAL, floor REAL, setpoint REAL, calling"
                      " INTEGER, supply REAL, ret REAL, session INTEGER)")
            c.execute("CREATE INDEX IF NOT EXISTS samples_ts ON samples(ts)")
            c.execute("CREATE TABLE IF NOT EXISTS events (ts INTEGER, zone"
                      " TEXT, event TEXT, detail TEXT)")
            c.execute("CREATE TABLE IF NOT EXISTS cycles (cycle_id TEXT, zone"
                      " TEXT, plan_hdh REAL, actual_hdh REAL, budget REAL,"
                      " delivered REAL, unplanned REAL, needed REAL,"
                      " morning_low REAL, floor_low REAL, k_before REAL,"
                      " k_after REAL, learned INTEGER, reason TEXT,"
                      " detail TEXT, PRIMARY KEY(cycle_id, zone))")
            for tbl, col in (("weather_hourly", "gti REAL"),
                             ("weather_hourly", "wind REAL"),
                             ("samples", "blinds REAL"),
                             ("samples", "lux REAL"),
                             ("samples", "away INTEGER"),
                             ("samples", "outdoor REAL"),
                             ("cycles", "plan_solar REAL"),
                             ("cycles", "actual_solar REAL")):
                try:
                    c.execute("ALTER TABLE %s ADD COLUMN %s" % (tbl, col))
                except sqlite3.OperationalError:
                    pass  # already there
            # Forecast as issued (weather_hourly is overwritten by later
            # fetches/analysis, so it can't tell us what we knew at the time).
            c.execute("CREATE TABLE IF NOT EXISTS forecast_snap (issued_ts"
                      " INTEGER, hour_ts INTEGER, temp REAL, cloud REAL,"
                      " gti REAL, wind REAL, PRIMARY KEY(issued_ts, hour_ts))")
            c.execute("CREATE TABLE IF NOT EXISTS predictions (cycle_id TEXT,"
                      " zone TEXT, issued_ts INTEGER, kind TEXT, t0 REAL,"
                      " pred_low REAL, persist_low REAL, actual_low REAL,"
                      " valid INTEGER, n_train INTEGER, plausible INTEGER,"
                      " coef TEXT, PRIMARY KEY(cycle_id, zone, issued_ts))")
            try:  # raw model output; pred_low is the blend
                c.execute("ALTER TABLE predictions ADD COLUMN model_low REAL")
            except sqlite3.OperationalError:
                pass
            for col in ("slab_low REAL", "slab_t REAL"):
                try:  # tb_slab prediction and estimated slab temp at issue
                    c.execute("ALTER TABLE predictions ADD COLUMN " + col)
                except sqlite3.OperationalError:
                    pass
            # One row per heat call: return-water dip (slab temp) and loop
            # transit time (call start -> hot front midpoint at the return).
            c.execute("CREATE TABLE IF NOT EXISTS loop_calls (zone TEXT,"
                      " t0 INTEGER, dip REAL, t_dip REAL, t_front REAL,"
                      " plateau REAL, valid INTEGER,"
                      " PRIMARY KEY(zone, t0))")
            # Shadow charge decision at window open (tb_slab): heat needed
            # to keep the night low >= target_low vs the k budget left.
            # Scored at grade by re-running the model from the stored state
            # with the heat and weather that actually happened.
            c.execute("CREATE TABLE IF NOT EXISTS decisions (cycle_id TEXT,"
                      " zone TEXT, issued_ts INTEGER, target REAL,"
                      " slab_t REAL, k_left REAL, slab_need REAL,"
                      " capped INTEGER, low_none REAL, low_with REAL,"
                      " rate REAL, state TEXT, params TEXT,"
                      " added REAL, hind_low REAL, actual_low REAL,"
                      " PRIMARY KEY(cycle_id, zone))")
            c.commit()

    def _init_kv(self):
        """Just what the ECO-0600 recovery needs, before anything else."""
        with self._db_lock:
            self._db.execute("CREATE TABLE IF NOT EXISTS kv (key TEXT"
                             " PRIMARY KEY, value TEXT)")
            self._db.execute("CREATE TABLE IF NOT EXISTS events (ts INTEGER,"
                             " zone TEXT, event TEXT, detail TEXT)")
            self._db.commit()

    def _margin_exclusion(self, cycle_id, zone, issued, ce):
        """-> why this decision's hindcast error shouldn't feed the margin,
        or '' if it should. Home mode counts from home_settle_h before the
        decision through the end of the graded cycle.
        -> None (unknown: stays unclassified, never counted) when the
        cycle has no grade row, or when no home sample was seen and the
        away samples don't cover min_sample_coverage of that span (absent
        history is not proof of away)."""
        t0 = int(issued - self.margin_settle_h * 3600)
        with self._db_lock:
            r = self._db.execute(
                "SELECT reason FROM cycles WHERE cycle_id=? AND zone=?",
                (cycle_id, zone)).fetchone()
            home = self._db.execute(
                "SELECT 1 FROM samples WHERE zone=? AND ts>=? AND ts<? AND"
                " away=0 LIMIT 1", (zone, t0, int(ce))).fetchone()
            seen = 0 if home else self._db.execute(
                "SELECT COUNT(*) FROM samples WHERE zone=? AND ts>=? AND"
                " ts<? AND away IS NOT NULL", (zone, t0, int(ce))).fetchone()[0]
        if r is None:
            return None
        why = tb_slab.margin_exclusion(
            [s.strip() for s in (r[0] or "").split(";")])
        if home:
            if "home mode" not in why:
                why = "; ".join(x for x in (why, "home mode within %.0fh"
                                            % self.margin_settle_h) if x)
            return why
        if why:
            return why      # excluded anyway
        span = max(1.0, ce - t0)
        if seen * self.sample_s / span < self.min_sample_coverage:
            return None
        return ""

    def _migrate_margin(self):
        """Add decisions.excluded if missing and classify every scored row
        that isn't yet (NULL = unknown, never counted in the margin). Runs
        each start, so an interrupted backfill resumes."""
        t0 = time.time()
        with self._db_lock:
            cols = {r[1] for r in self._db.execute(
                "PRAGMA table_info(decisions)")}
            if "excluded" not in cols:
                self._db.execute(
                    "ALTER TABLE decisions ADD COLUMN excluded TEXT")
                self._db.commit()
            rows = self._db.execute(
                "SELECT cycle_id, zone, issued_ts FROM decisions WHERE"
                " hind_low IS NOT NULL AND excluded IS NULL").fetchall()
        self._has_excluded = True
        updates = []
        for cid, zone, issued in rows:
            try:
                ce = dt.datetime.strptime(cid, "%Y-%m-%d").replace(
                    hour=self.grade_time.hour, minute=self.grade_time.minute,
                    tzinfo=self.tz) + dt.timedelta(days=1)
            except ValueError:
                continue
            why = self._margin_exclusion(cid, zone, issued, ce.timestamp())
            if why is not None:     # unknown stays NULL (retried next start)
                updates.append((why, cid, zone))
        if rows and len(updates) < len(rows):
            self.log("margin backfill: %d of %d scored nights left"
                     " unclassified (no grade or no away history)"
                     % (len(rows) - len(updates), len(rows)))
        if not updates:
            return
        with self._db_lock:
            with self._db:    # one transaction
                self._db.executemany(
                    "UPDATE decisions SET excluded=? WHERE cycle_id=? AND"
                    " zone=?", updates)
        self.log("margin backfill: %d of %d scored nights excluded (%.2fs)"
                 % (sum(1 for u in updates if u[0]), len(updates),
                    time.time() - t0))

    def _kv_get(self, key):
        with self._db_lock:
            r = self._db.execute("SELECT value FROM kv WHERE key=?",
                                 (key,)).fetchone()
        return json.loads(r[0]) if r else None

    def _kv_set(self, key, value):
        with self._db_lock:
            self._db.execute("INSERT OR REPLACE INTO kv VALUES (?,?)",
                             (key, json.dumps(value)))
            self._db.commit()

    def _load_k(self):
        with self._db_lock:
            rows = dict(self._db.execute("SELECT zone, k FROM k_values"))
        return {z["name"]: float(rows.get(z["name"], z["k_init"]))
                for z in self.zones}

    def _save_k(self, zone, k):
        with self._db_lock:
            self._db.execute("INSERT OR REPLACE INTO k_values VALUES (?,?,?)",
                             (zone, k, dt.datetime.now(self.tz).isoformat()))
            self._db.commit()

    def _save_live(self):
        self._kv_set("live", self.live)

    def _event(self, zone, event, detail=""):
        self.log("%s %s %s" % (zone or "-", event, detail))
        with self._db_lock:
            self._db.execute("INSERT INTO events VALUES (?,?,?,?)",
                             (int(time.time()), zone, event, str(detail)))
            self._db.commit()

    # ============================================================= helpers ==
    def _now(self):
        return dt.datetime.now(self.tz)

    def _cycle_bounds(self, now=None):
        now = now or self._now()
        start = now.replace(hour=self.grade_time.hour,
                            minute=self.grade_time.minute,
                            second=0, microsecond=0)
        if now < start:
            start -= dt.timedelta(days=1)
        return start, start + dt.timedelta(days=1)

    def _at(self, day_dt, t):
        return day_dt.replace(hour=t.hour, minute=t.minute, second=0,
                              microsecond=0)

    def _is_away(self):
        return str(self.get_state(self.away_entity)) == self.away_state

    def _backup_on(self):
        if not self.backup_entity:
            return False
        return str(self.get_state(self.backup_entity)) == "on"

    def _backup_off(self, now):
        """The boost needs the backup explicitly off on BOTH sources: the
        backup entity reads 'off' (not unavailable/unknown) AND the
        current HBX snapshot's polled_relays.backup is False (same poll
        as data_acquired_at; HA publishes the entity apart, so it can
        still show 'off' after a poll saw the backup on)."""
        if not self.backup_entity:
            return False
        if str(self.get_state(self.backup_entity)) != "off":
            return False
        at = (self.get_state(self.boost_entity, attribute="all")
              or {}).get("attributes") or {}
        pr = at.get("polled_relays")
        return (self._hbx_fresh(at, now) is not None
                and isinstance(pr, dict) and pr.get("backup") is False)

    def _backup_off_since(self, now):
        """When the backup last changed state (so a restart doesn't restart
        the cooldown); falls back to now. An HA restart resets last_changed,
        so if our own samples show we were watching through the whole
        cooldown and never saw the backup on, use when we last saw it."""
        if not self.backup_entity:
            return 0.0
        span = self.backup_cooldown_min * 60
        last_on = float(self._kv_get("backup_last_on") or 0)
        if last_on < now - span:
            with self._db_lock:
                ts = [r[0] for r in self._db.execute(
                    "SELECT DISTINCT ts FROM samples WHERE ts >= ?"
                    " ORDER BY ts", (now - span - 300,))]
            pts = ts + [now]
            if (ts and ts[0] <= now - span + 300 and
                    max(b - a for a, b in zip(pts, pts[1:])) <= 300):
                return last_on
        try:
            lc = self.get_state(self.backup_entity, attribute="last_changed")
            ts = dt.datetime.fromisoformat(str(lc)).timestamp()
        except Exception:
            return now
        return min(now, ts)

    def _read(self, entity):
        """-> (value, age_s) ; value None if unavailable."""
        st = self.get_state(entity, attribute="all") or {}
        val = _num(st.get("state"))
        ts = _parse_iso(st.get("last_reported")) or _parse_iso(
            st.get("last_updated"))
        age = (self._time() - ts) if ts else None
        return val, age

    def _climate(self, z):
        st = self.get_state(z["climate"], attribute="all") or {}
        at = st.get("attributes", {}) or {}
        return {
            "available": st.get("state") not in (None, "unavailable",
                                                 "unknown"),
            "action": at.get("hvac_action"),
            "setpoint": _num(at.get("temperature")),
            "air": _num(at.get("current_temperature")),
        }

    def _outdoor(self):
        vals = [_num(self.get_state(e)) for e in self.outdoor_entities]
        vals = [v for v in vals if v is not None and -50.0 < v < 50.0]
        return round(min(vals), 2) if vals else None

    def _measured_hourly(self, start_ts, end_ts):
        """{hour_ts: mean measured outdoor temp} from samples.

        Sunny hours (Open-Meteo shortwave > outdoor_sunny_sw) take the
        analysis temperature: the probes read up to ~2C warm in sun."""
        with self._db_lock:
            rows = self._db.execute(
                "SELECT ts, outdoor FROM samples WHERE zone=? AND ts>=? AND"
                " ts<? AND outdoor IS NOT NULL",
                (self.zones[0]["name"], int(start_ts),
                 int(end_ts))).fetchall()
            wx = {int(h): (t, sw) for h, t, sw in self._db.execute(
                "SELECT hour_ts, temp, sw FROM weather_hourly WHERE"
                " hour_ts>=? AND hour_ts<=?",
                (int(start_ts) - 3600, int(end_ts) + 3600)).fetchall()}
        b = {}
        for ts, v in rows:
            b.setdefault(int(ts // 3600 * 3600), []).append(v)
        out = {}
        for h, v in b.items():
            out[h] = sum(v) / len(v)
            # Open-Meteo shortwave is the mean over the preceding hour.
            sw = [wx[k][1] for k in (h, h + 3600)
                  if k in wx and wx[k][1] is not None]
            if (sw and max(sw) > self.sunny_sw and h in wx
                    and wx[h][0] is not None):
                out[h] = wx[h][0]
        return out

    def _measured_hdh(self, start_dt, end_dt):
        hrs = self._measured_hourly(start_dt.timestamp(), end_dt.timestamp())
        expected = int(round((end_dt - start_dt).total_seconds() / 3600))
        if not hrs or len(hrs) < self.min_outdoor_cov * expected:
            return None
        return sum(max(0.0, self.hdh_base - v) for v in hrs.values()) * (
            expected / float(len(hrs)))

    def _floor(self, z):
        vals = [_num(self.get_state(e)) for e in z["floor_entities"]]
        vals = [v for v in vals if v is not None]
        return round(sum(vals) / len(vals), 2) if vals else None

    def _blinds(self, z):
        """Mean open fraction of the zone's covers (1 = fully open)."""
        vals = []
        for e in z["covers"]:
            st = self.get_state(e, attribute="all") or {}
            pos = _num((st.get("attributes") or {}).get("current_position"))
            if pos is not None:
                vals.append(pos / 100.0)
            elif st.get("state") in ("open", "closed"):
                vals.append(1.0 if st["state"] == "open" else 0.0)
        return round(sum(vals) / len(vals), 2) if vals else None

    def _is_live(self, name):
        return not self.dry_run or name in self.live_zones

    def _any_live(self):
        return not self.dry_run or bool(self.live_zones)

    def _apply(self, z, temp, why, force=False, gate=None):
        """-> True once the write is dispatched. The journal (kv last_cmd)
        is saved first, so a crash right after a charge_setpoint write still
        knows a restore is owed; a charge write isn't sent if it can't be.
        `gate()` is checked after the journal save, right before the
        dispatch (the save can be slow); False rolls the entry back."""
        name = z["name"]
        if not (force or self._is_live(name)):
            self.log("[dry_run] would set %s -> %.1fC (%s)" % (
                z["climate"], temp, why))
            return False
        cmds = self._cmds()
        prev = cmds.get(name)
        sp = round(float(temp), 1)
        charge = abs(sp - self.charge_setpoint) <= SP_TOL
        cmds[name] = {"sp": sp, "at": self._time(),
                      "owe": charge or bool((prev or {}).get("owe")),
                      "force": bool(force), "last": (prev or {}).get("last")}

        def rollback():
            if prev:
                cmds[name] = prev
            else:
                cmds.pop(name, None)

        try:
            self._kv_set("last_cmd", cmds)
        except Exception as exc:  # noqa: BLE001
            self.log("last_cmd save failed: %s" % exc, level="WARNING")
            if charge:
                rollback()
                return False
        # a person may have changed it since the caller's read: a charge
        # write needs the baseline (or our own 22, for a retry); a restore
        # only puts back our own charge_setpoint (or re-sends itself)
        c = self._climate(z)
        now_sp = c["setpoint"] if c["available"] else None
        zs = (self.live or {}).get("zones", {}).get(name) or {}
        sess = zs.get("session")
        if charge:
            ok = (abs(now_sp - self.away_setpoint) <= SP_TOL
                  or (sess and abs(now_sp - sp) <= SP_TOL)
                  if now_sp is not None else True)
        else:
            ok = (now_sp is None or abs(now_sp - sp) <= SP_TOL
                  or abs(now_sp - self.charge_setpoint) <= SP_TOL)
        if not ok:
            if (charge and not sess
                    and abs(now_sp - self.charge_setpoint) <= SP_TOL):
                rollback()   # maybe our late 22: keep earlier debt as is
            else:
                cmds.pop(name, None)   # a person's value: theirs now
            self._save_cmds()
            self.log("%s: reads %.1fC (not ours), %.1fC (%s) not sent"
                     % (z["climate"], now_sp, temp, why))
            if sess:
                self._invalidate(zs, "override during charge %.1f" % now_sp)
                self._end_session(name, "manual override", restore=False)
            return False
        if not self._is_away():
            # bdl_modes owns the thermostats now: no write, and no debt
            # or claim on the zone
            cmds.pop(name, None)
            self._save_cmds()
            self.log("%s: not away, %.1fC (%s) not sent" % (
                z["climate"], temp, why))
            return False
        if gate is not None and not gate():
            # limits at a fresh time, last: local, no I/O before dispatch
            rollback()
            self._save_cmds()
            return False
        cmds[name]["at"] = self._time()   # CONFIRM_S counts from dispatch
        self.call_service("climate/set_temperature", entity_id=z["climate"],
                          temperature=temp)
        self._event(name, "set_temperature", "%.1f (%s)" % (temp, why))
        self._save_cmds()
        return True

    def _cmds(self):
        """zone -> our last setpoint write {sp, at, owe, force, seen,
        foreign, last}. `owe`: a restore to away_setpoint is owed (set by
        a charge write; cleared LATE_WRITE_S after a confirmed restore
        write, or when a person or bdl_modes takes the zone). `seen`: the
        zone read our value CONFIRM_S after the write was dispatched. `foreign`: the zone showed a setpoint that isn't ours.
        `force`: a shadow-zone (probe) write. `last`: the last setpoint
        read."""
        if self._last_cmd is None:
            self._last_cmd = self._kv_get("last_cmd") or {}
        return self._last_cmd

    def _save_cmds(self):
        try:
            self._kv_set("last_cmd", self._cmds())
        except Exception as exc:  # noqa: BLE001
            self.log("last_cmd save failed: %s" % exc, level="WARNING")

    def _drop_cmd(self, name):
        """A person or bdl_modes has the zone: no debt, no ownership."""
        if self._cmds().pop(name, None) is not None:
            self._save_cmds()

    def _track_cmd(self, name, c):
        lc = self._cmds().get(name)
        if not lc:
            return
        v = c.get("setpoint")
        old = dict(lc)
        age = self._time() - lc["at"]
        if (lc.get("owe") and age >= LATE_WRITE_S and lc.get("seen")
                and abs(lc["sp"] - self.away_setpoint) <= SP_TOL
                and not (v is not None
                         and abs(v - self.charge_setpoint) <= SP_TOL)):
            # the watch after a confirmed restore ends at its deadline,
            # whatever the zone reads (a 22 showing now is reset first)
            lc["owe"] = False
        if v is None:
            if lc != old:
                self._save_cmds()
            return
        at_away = abs(v - self.away_setpoint) <= SP_TOL
        at_charge = abs(v - self.charge_setpoint) <= SP_TOL
        if abs(v - lc["sp"]) <= SP_TOL:
            if not lc.get("seen") and age >= CONFIRM_S:
                lc["seen"] = True
        elif not (at_away or at_charge) or (
                lc.get("seen") and not (at_charge and lc.get("owe"))):
            # not our value: a person (or bdl_modes) has the zone. A 22
            # while a restore is still owed is a late charge write of
            # ours (the orphan reset handles it).
            lc["foreign"] = True
            lc["owe"] = False
        if at_away and age >= LATE_WRITE_S:
            lc["owe"] = False   # nothing late landed in time
        lc["last"] = v
        if lc != old:
            self._save_cmds()

    # ============================================================= weather ==
    def _refresh_weather(self, kwargs):
        params = {
            "latitude": self.lat, "longitude": self.lon,
            "elevation": self.elev,
            "hourly": "temperature_2m,cloud_cover,shortwave_radiation,"
                      "global_tilted_irradiance,wind_speed_10m",
            "tilt": self.solar_tilt, "azimuth": self.solar_azimuth,
            "past_days": 3, "forecast_days": 3,
            "timezone": "UTC", "timeformat": "unixtime",
        }
        if self.weather_model:
            params["models"] = self.weather_model
        try:
            r = requests.get(OPEN_METEO_URL, params=params, timeout=25)
            r.raise_for_status()
            h = r.json()["hourly"]
            ts, temp = h["time"], h["temperature_2m"]
            cloud = h.get("cloud_cover") or [None] * len(ts)
            sw = h.get("shortwave_radiation") or [None] * len(ts)
            gti = h.get("global_tilted_irradiance") or [None] * len(ts)
            wind = h.get("wind_speed_10m") or [None] * len(ts)
            if not ts or len(temp) != len(ts):
                raise ValueError("malformed hourly payload")
            now = time.time()
            ahead = [t for t, v in zip(ts, temp)
                     if now <= t < now + 24 * 3600 and v is not None]
            if len(ahead) < 22:
                raise ValueError("only %d valid forecast hours ahead"
                                 % len(ahead))
            fetched = int(now)
            rows = [(int(t), _num(v), _num(c), _num(s), fetched, _num(g),
                     _num(wd))
                    for t, v, c, s, g, wd in zip(ts, temp, cloud, sw, gti,
                                                 wind)
                    if v is not None]
            snap = [(fetched, r[0], r[1], r[2], r[5], r[6]) for r in rows
                    if now - 3600 <= r[0] < now + 30 * 3600]
            with self._db_lock:
                self._db.executemany(
                    "INSERT OR REPLACE INTO weather_hourly (hour_ts, temp,"
                    " cloud, sw, fetched_ts, gti, wind) VALUES"
                    " (?,?,?,?,?,?,?)", rows)
                self._db.executemany(
                    "INSERT OR REPLACE INTO forecast_snap VALUES"
                    " (?,?,?,?,?,?)", snap)
                self._db.commit()
            self.weather_ok_ts = fetched
            self._kv_set("weather_ok_ts", fetched)
            self.log("weather: %d hourly rows (next: %.1fC)" % (
                len(rows), _num(temp[ts.index(ahead[0])]) or 0), level="DEBUG")
        except Exception as exc:  # noqa: BLE001
            self.log("weather fetch FAILED: %s" % exc, level="WARNING")
        self._check_weather()
        # A plan may have been blocked waiting for weather.
        with self._ctl:
            if self._started and self.live and self.live.get("plan_error"):
                self._make_plan(retry=True)

    def _check_weather(self):
        age_h = (time.time() - self.weather_ok_ts) / 3600.0
        if age_h > self.weather_stale_h:
            last = (dt.datetime.fromtimestamp(self.weather_ok_ts, self.tz)
                    .strftime("%Y-%m-%d %H:%M") if self.weather_ok_ts
                    else "never")
            self._set_problem(
                "weather", True,
                "Open-Meteo weather has not updated for %.1f h (last good: "
                "%s). Thermal Battery cannot plan or learn; zones fall back "
                "to their %.0fC thermostats." % (age_h, last,
                                                 self.away_setpoint))
        else:
            self._set_problem("weather", False)

    def _hourly(self, start_dt, end_dt):
        with self._db_lock:
            return self._db.execute(
                "SELECT hour_ts, temp, cloud, sw FROM weather_hourly WHERE"
                " hour_ts>=? AND hour_ts<? ORDER BY hour_ts",
                (int(start_dt.timestamp()), int(end_dt.timestamp()))).fetchall()

    def _hdh(self, start_dt, end_dt):
        rows = self._hourly(start_dt, end_dt)
        expected = int(round((end_dt - start_dt).total_seconds() / 3600))
        if len(rows) < expected - 2:
            return None, rows
        hdh = sum(max(0.0, self.hdh_base - r[1]) for r in rows) * (
            expected / float(len(rows)))
        return hdh, rows

    def _solar(self, start_dt, end_dt):
        """Sun on the window plane over the period, kWh/m2 (None if missing)."""
        with self._db_lock:
            vals = [r[0] for r in self._db.execute(
                "SELECT gti FROM weather_hourly WHERE hour_ts>=? AND"
                " hour_ts<?", (int(start_dt.timestamp()),
                               int(end_dt.timestamp())))]
        expected = int(round((end_dt - start_dt).total_seconds() / 3600))
        vals = [v for v in vals if v is not None]
        if len(vals) < expected - 2:
            return None
        return round(sum(vals) / 1000.0 * expected / float(len(vals)), 2)
    def _new_live(self, cycle_start, partial):
        return {
            "cycle_id": cycle_start.strftime("%Y-%m-%d"),
            "cycle_start": cycle_start.timestamp(),
            "partial": partial,
            "plan_hdh": None, "plan_error": None,
            "window_start": None, "window_end": None,
            "zones": {z["name"]: {
                "budget": None, "k_used": None,
                "delivered": 0.0, "unplanned": 0.0, "unplanned_min": 0.0,
                "run_min": 0.0, "session": None, "done": False,
                "call_start": None, "invalid": [], "restore": None,
                "stop_reason": None,
            } for z in self.zones},
        }

    def _startup_cycle(self):
        cs, _ = self._cycle_bounds()
        cid = cs.strftime("%Y-%m-%d")
        if self.live and self.live.get("cycle_id") == cid:
            # Same cycle - make sure new zones exist.
            for z in self.zones:
                self.live["zones"].setdefault(
                    z["name"], self._new_live(cs, True)["zones"][z["name"]])
            # a reload isn't a reason to stop charging for the day
            for zs in self.live["zones"].values():
                if zs.get("stop_reason") == "terminate":
                    zs["done"] = False
                    zs["stop_reason"] = None
            self.live["slab_ts"] = None
            if self.live.get("plan_hdh") is None:
                self._make_plan(retry=True)
            elif self.live.get("window_max_hours", self.window_hours) \
                    != self.window_max_hours:
                self._make_plan(retry=True)
            self._event(None, "resume_cycle", cid)
            return
        if self.pending_grade:
            self._finish_grade("late")
        if self.live:
            self._event(None, "late_grade", self.live.get("cycle_id"))
            self._grade()
        self.live = self._new_live(cs, partial=True)
        self._make_plan()

    def _on_grade_time(self, kwargs):
        with self._ctl:
            self._roll_cycle()

    def _roll_cycle(self):
        cs, _ = self._cycle_bounds()
        if self.live and self.live.get("cycle_id") == cs.strftime("%Y-%m-%d"):
            return  # already rolled (tick and run_daily can race)
        self._refresh_weather({})
        if self.pending_grade:
            self._finish_grade("next roll")
        old = self.live
        if old:
            for name, zs in old["zones"].items():
                if zs.get("session"):
                    self._end_session(name, "grade", restore=True)
        self.live = self._new_live(cs, partial=False)
        held = []
        if old:
            for name, zs in old["zones"].items():
                nz = self.live["zones"].get(name)
                if nz is not None:
                    nz["call_start"] = zs.get("call_start")
                if zs.get("call_start") is not None:
                    zs["carry"] = True
                    zs["carry_start"] = zs["call_start"]
                    held.append(name)
        self._make_plan()
        self._predict("plan")
        if old and (held or self.carry_grace_min > 0):
            self.pending_grade = old
            self._kv_set("pending_grade", old)
            self._event(None, "grade_held", "%s carrying %s" % (
                old.get("cycle_id"), held or "none (grace)"))
        else:
            if old:
                self._grade(old)
            self._after_grade()

    def _finish_grade(self, why):
        p = self.pending_grade
        if not p:
            return
        self.pending_grade = None
        self._kv_set("pending_grade", None)
        carried = {n: round(z.get("unplanned", 0.0), 1)
                   for n, z in p["zones"].items() if z.get("carry_start")}
        self._event(None, "grade_release", "%s (%s) carried zones %s" % (
            p.get("cycle_id"), why, carried))
        self._grade(p)
        self._rebudget()
        self._after_grade()

    def _after_grade(self):
        if self.slab_enabled:
            self._slab_refit_async()

    def _rebudget(self):
        """k may have changed at a deferred grade: re-size today's budgets
        for zones that have not started charging."""
        live = self.live
        hdh = live.get("plan_hdh") if live else None
        if hdh is None:
            return
        changed = {}
        for z in self.zones:
            zs = live["zones"][z["name"]]
            if zs.get("session") or zs.get("done") or zs["delivered"] > 0:
                continue
            k = self.k[z["name"]]
            b = round(min(k * hdh, z["max_budget"]), 1)
            if b != zs.get("budget"):
                changed[z["name"]] = (zs.get("budget"), b)
            zs["k_used"] = round(k, 4)
            zs["budget"] = b
        self._save_live()
        if changed:
            self._event(None, "rebudget", "%s %s" % (live["cycle_id"],
                                                    changed))

    def _carry_zone(self, name, calling, new_call, session, now):
        """Pending-cycle zone dict that a backstop call's heat should be
        booked to, or None."""
        p = self.pending_grade
        if not p:
            return None
        pz = p["zones"].get(name)
        if pz is None:
            return None
        if pz.get("carry"):
            if calling and not session:
                return pz
            pz["carry"] = False
            pz["carry_end"] = now
            return None
        if (new_call and not session and now < p["cycle_start"] + 86400
                + self.carry_grace_min * 60):
            pz["carry"] = True
            pz.setdefault("carry_start", now)
            self._event(name, "carry_call", "backstop call within %.0f min"
                        " of grade time booked to %s" % (
                            self.carry_grace_min, p.get("cycle_id")))
            return pz
        return None

    def _on_predict_time(self, kwargs):
        with self._ctl:
            self._predict("replan")

    def _make_plan(self, retry=False):
        live = self.live
        cs = dt.datetime.fromtimestamp(live["cycle_start"], self.tz)
        ce = cs + dt.timedelta(days=1)
        hdh, rows = self._hdh(cs, ce)
        if hdh is None:
            live["plan_error"] = "no forecast for cycle"
            self._save_live()
            self._set_problem("plan", True, "Thermal Battery could not plan "
                              "cycle %s: no weather forecast. No charging "
                              "today; thermostats are the backstop."
                              % live["cycle_id"])
            return
        # Warmest contiguous block inside [earliest, latest].
        temps = {r[0]: r[1] for r in rows}
        best = None
        day = cs
        t = self._at(day, self.window_earliest)
        last_start = self._at(day, self.window_latest) - dt.timedelta(
            hours=self.window_hours)
        while t <= last_start:
            hs = [temps.get(int((t + dt.timedelta(hours=i)).timestamp()))
                  for i in range(self.window_hours)]
            hs = [x for x in hs if x is not None]
            if hs:
                m = sum(hs) / len(hs)
                if best is None or m > best[0]:
                    best = (m, t)
            t += dt.timedelta(hours=1)
        ws = best[1] if best else self._at(day, self.window_earliest)
        we = ws + dt.timedelta(hours=self.window_hours)
        live["charge_duty"] = (self._charge_duty(time.time())
                              if self.window_max_hours > self.window_hours
                              else 1.0)
        live["window_capacity"] = {}
        if self.window_max_hours > self.window_hours and self.slab_enabled:
            choice = self._adaptive_window(cs, ce, temps)
            if choice:
                ws = dt.datetime.fromtimestamp(choice["start"], self.tz)
                we = dt.datetime.fromtimestamp(choice["end"], self.tz)
                best = (choice["mean"], ws)
                live["window_capacity"] = choice["results"]
                self._event(None, "window_capacity",
                            "%dh duty=%.2f deficit=%.2fC %s" % (
                                choice["hours"], live["charge_duty"],
                                choice["deficit"],
                                {n: round(r["low_with"], 2)
                                 for n, r in choice["results"].items()}))
        live["window_max_hours"] = self.window_max_hours
        live["plan_hdh"] = round(hdh, 1)
        live["plan_solar"] = self._solar(cs, ce)
        live["plan_error"] = None
        live["window_start"] = ws.timestamp()
        live["window_end"] = we.timestamp()
        live["slab_ts"] = None
        live["window_mean_c"] = round(best[0], 1) if best else None
        for z in self.zones:
            zs = live["zones"][z["name"]]
            k = self.k[z["name"]]
            zs["k_used"] = round(k, 4)
            zs["budget"] = round(min(k * hdh, z["max_budget"]), 1)
        self._save_live()
        self._set_problem("plan", False)
        self._event(None, "plan", "%s HDH=%.1f sun=%s kWh/m2 window=%s-%s (%.1fC) budgets=%s%s"
                    % (live["cycle_id"], hdh, live.get("plan_solar"),
                       ws.strftime("%H:%M"),
                       we.strftime("%H:%M"), live.get("window_mean_c") or 0,
                       {n: s["budget"] for n, s in live["zones"].items()},
                       " (retry)" if retry else ""))

    def _charge_duty(self, now):
        with self._db_lock:
            rows = self._db.execute(
                "SELECT ts,zone,event,detail FROM events WHERE ts>=?"
                " AND event IN ('session_start','session_end')"
                " ORDER BY ts", (int(now - 7 * 86400),)).fetchall()
        return tb_plan.backup_duty(rows, self.backup_cooldown_min)

    def _adaptive_window(self, cs, ce, temperatures):
        now = time.time()
        t_now = int(now // tb_slab.STEP * tb_slab.STEP)
        end = ce.timestamp()
        future = tb_slab.build_steps(
            [], self._weather_rows(t_now, end), t_now, end)
        if not future or any(r["Tout"] is None for r in future):
            self._event(None, "window_fallback", "incomplete forecast")
            return None
        zones = []
        for z in self.zones:
            name = z["name"]
            if not self._is_live(name):
                continue
            p = (self._slab_params.get(name) or {}).get("p")
            if not p:
                self._event(name, "window_fallback", "no slab fit")
                return None
            hist = self._slab_steps(
                name, now - self.predict_train_days * 86400, t_now)
            x, _, _, _ = tb_slab.kfilter(p, hist, z["air_coarse"])
            if x is None:
                self._event(name, "window_fallback", "no slab state")
                return None
            margin, _ = self._margin(name, now)
            zones.append({
                "name": name, "params": p, "state": x,
                "rate": tb_slab.charge_rate(hist) or 200.0,
                "target": self.target_low + margin, "load": z["load"],
                "max_run_min": max(0.0, z["max_run_min"]
                                   - self.live["zones"][name]["run_min"]),
                "night_start": self._at(cs, self.night_start).timestamp(),
                "cycle_end": end,
            })
        if not zones:
            return None
        return tb_plan.choose_window(
            zones, future, temperatures,
            int(self._at(cs, self.window_earliest).timestamp()),
            int(self._at(cs, self.window_latest).timestamp()),
            self.window_hours, self.window_max_hours, self.max_load,
            self.live["charge_duty"])

    # ========================================================== predictor ==
    def _zone_steps(self, name, start_ts, end_ts):
        with self._db_lock:
            samples = self._db.execute(
                "SELECT ts, air, calling, supply, ret, away, outdoor FROM"
                " samples WHERE zone=? AND ts>=? AND ts<? ORDER BY ts",
                (name, int(start_ts), int(end_ts))).fetchall()
            weather = self._db.execute(
                "SELECT hour_ts, temp, gti FROM weather_hourly WHERE"
                " hour_ts>=? AND hour_ts<? ORDER BY hour_ts",
                (int(start_ts) - 7200, int(end_ts) + 7200)).fetchall()
        return tb_model.build_steps(samples, weather, start_ts, end_ts,
                                    self.sample_s / 60.0)

    # ------------------------------------------------------- slab model --
    def _slab_samples(self, name, start_ts, end_ts):
        with self._db_lock:
            return self._db.execute(
                "SELECT ts, air, calling, supply, ret, away, outdoor, floor"
                " FROM samples WHERE zone=? AND ts>=? AND ts<? ORDER BY ts",
                (name, int(start_ts), int(end_ts))).fetchall()

    def _slab_steps(self, name, start_ts, end_ts, samples=None):
        if samples is None:
            samples = self._slab_samples(name, start_ts, end_ts)
        with self._db_lock:
            weather = self._db.execute(
                "SELECT hour_ts, temp, gti FROM weather_hourly WHERE"
                " hour_ts>=? AND hour_ts<? ORDER BY hour_ts",
                (int(start_ts) - 7200, int(end_ts) + 7200)).fetchall()
        return tb_slab.build_steps(samples, weather, start_ts, end_ts,
                                   self.sample_s / 60.0)

    def _slab_refit_async(self):
        if self._slab_busy:
            return
        self._slab_busy = True
        threading.Thread(target=self._slab_refit, name="tb_slab_fit",
                         daemon=True).start()

    def _slab_refit(self):
        """Background: log new heat calls (dip + loop transit) and refit
        each zone's slab model, warm-started from yesterday's fit."""
        try:
            now = time.time()
            start = now - self.predict_train_days * 86400
            for z in self.zones:
                name = z["name"]
                samples = self._slab_samples(name, start, now)
                self._log_loop_calls(name, samples, now)
                steps = self._slab_steps(name, start, now, samples)
                prev = (self._slab_params.get(name) or {}).get("p")
                t0 = time.time()
                p, cost, n = tb_slab.fit(steps, z["air_coarse"], start=prev)
                self._slab_params[name] = {
                    "p": {k: round(v, 6) for k, v in p.items()},
                    "ts": int(now), "n": n, "v": SLAB_FIT_VERSION}
                self.log("slab fit %s: %s (n=%d, %.1fs)" % (
                    name, " ".join("%s=%.3g" % (k, v) for k, v in p.items()),
                    n, time.time() - t0))
            self._kv_set("slab_params", self._slab_params)
        except Exception as exc:  # noqa: BLE001
            self.log("slab refit failed: %s" % exc, level="WARNING")
        finally:
            self._slab_busy = False

    def _log_loop_calls(self, name, samples, now):
        for c in tb_slab.call_signatures(samples):
            # wait for the plateau before recording a call
            if now - c["t0"] < tb_slab.FRONT_PLATEAU_MIN * 60 + 600:
                continue
            with self._db_lock:
                cur = self._db.execute(
                    "INSERT OR IGNORE INTO loop_calls (zone, t0, dip, t_dip,"
                    " t_front, plateau, valid) VALUES (?,?,?,?,?,?,?)",
                    (name, int(c["t0"]), c["dip"], c["t_dip"], c["t_front"],
                     c["plateau"], int(c["valid"])))
                self._db.commit()
            if cur.rowcount:
                self._event(name, "loop_call", "call %s: dip %.2f C at"
                            " %.1f min, hot front %s, plateau %s%s" % (
                                self._hhmm_ts(c["t0"]), c["dip"], c["t_dip"],
                                "%.1f min" % c["t_front"] if c["t_front"]
                                else "-",
                                "%.1f C" % c["plateau"] if c["plateau"]
                                else "-",
                                "" if c["valid"] else " (not a slab reading)"))

    def _hhmm_ts(self, ts):
        return dt.datetime.fromtimestamp(ts, self.tz).strftime("%m-%d %H:%M")

    def _slab_predict(self, z, now, t_now, ce, m0):
        """-> (morning low, slab temp now) or None."""
        name = z["name"]
        p = (self._slab_params.get(name) or {}).get("p") \
            or tb_slab.default_params()
        hist = self._slab_steps(
            name, now - self.predict_train_days * 86400, t_now)
        x, _, _, _ = tb_slab.kfilter(p, hist, z["air_coarse"])
        if x is None:
            return None
        future = tb_slab.build_steps(
            [], self._weather_rows(t_now, ce), t_now, ce)
        if any(r["Tout"] is None for r in future):
            return None
        sim = tb_slab.simulate(p, x, future)
        lows = [a for (a, _), r in zip(sim, future) if m0 <= r["t"] < ce]
        return (min(lows), x[1]) if lows else None

    def _slab_decide(self, now, replan=False):
        """Size each zone's charge with the slab model: the smallest charge
        from now that keeps the night low >= target_low + margin, from the
        filtered air/slab state (so a warm room or slab, sun and earlier
        heat all count) and the latest forecast. Live zones charge exactly
        this (zero included); the k budget is only the fallback. The first
        decision of the cycle is stored in `decisions` for scoring;
        replans only log."""
        live = self.live
        cs = dt.datetime.fromtimestamp(live["cycle_start"], self.tz)
        ce = (cs + dt.timedelta(days=1)).timestamp()
        ns = self._at(cs, self.night_start).timestamp()
        we = live["window_end"]
        step = tb_slab.STEP
        t_now = int(now // step * step)
        weather = self._weather_rows(t_now, ce)
        parts = []
        for z in self.zones:
            name = z["name"]
            zs = live["zones"][name]
            p = (self._slab_params.get(name) or {}).get("p")
            if not p:
                parts.append("%s: no fit" % name)
                continue
            hist = self._slab_steps(
                name, now - self.predict_train_days * 86400, t_now)
            x, _, _, _ = tb_slab.kfilter(p, hist, z["air_coarse"])
            future = tb_slab.build_steps([], weather, t_now, ce)
            if x is None or any(r["Tout"] is None for r in future):
                parts.append("%s: no state/forecast" % name)
                continue
            rate = tb_slab.charge_rate(hist) or 200.0
            duty = live.get("charge_duty", 1.0)
            cap = min(rate * duty * max(0.0, we - t_now) / step,
                      rate * max(0.0, z["max_run_min"]
                                 - zs["run_min"]) * 60 / step)
            margin, n_err = self._margin(name, now)
            zs["margin"] = round(margin, 2)
            target = self.target_low + margin
            res = tb_slab.required_charge(p, x, future, t_now, we,
                                          rate * duty, cap,
                                          target, ns, ce)
            if res is None:
                parts.append("%s: no night steps" % name)
                continue
            need, l0, l1, capped = res
            k_left = max(0.0, (zs["budget"] or 0) - zs["delivered"]
                         - zs["unplanned"])
            if not replan:
                with self._db_lock:
                    self._db.execute(
                        "INSERT OR REPLACE INTO decisions (cycle_id, zone,"
                        " issued_ts, target, slab_t, k_left, slab_need,"
                        " capped, low_none, low_with, rate, state, params)"
                        " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
                        (live["cycle_id"], name, t_now, round(target, 2),
                         round(x[1], 2), round(k_left, 1), round(need, 1),
                         int(capped), round(l0, 2), round(l1, 2),
                         round(rate, 1),
                         json.dumps([round(v, 4) for v in x]),
                         json.dumps(p)))
                    self._db.commit()
            # Heat since t_now isn't in the filtered state: count it
            # against this need.
            mark = zs.get("heat_mark")
            base = (mark[1] if mark and mark[0] == t_now
                    else zs.get("heat", 0.0))
            zs["slab"] = {"need": round(need, 1), "base": round(base, 1),
                          "ts": now}
            zs["slab_need"] = round(need, 1)
            zs["capped"] = bool(capped)
            charge = ""
            if self._is_live(name):
                left = self._remaining(zs)
                charge = (" -> charge %.0f" % left if left > self.min_charge
                          else " -> none")
                if (left > self.min_charge and zs["done"]
                        and zs["stop_reason"] in ("no need",
                                                  "budget reached")):
                    zs["done"] = False
                    zs["stop_reason"] = None
                    charge += " (reopened)"
            parts.append("%s: slab %.0f%s vs k %.0f (Ts %.1f, low %.1f->%.1f,"
                         " margin %.2f n=%d)%s"
                         % (name, need, " CAPPED" if capped else "", k_left,
                            x[1], l0, l1, margin, n_err, charge))
        self._event(None, "slab_replan" if replan else "slab_decision",
                    "%s target %.1f | %s" % (live["cycle_id"],
                                             self.target_low,
                                             " | ".join(parts)))

    def _margin(self, name, now):
        """-> (margin C, n errors): how far above target_low to size a slab
        charge, from the zone's recent hindcast optimism. Only nights
        classified as valid (excluded = '') count."""
        if not self._has_excluded:
            errs = []
        else:
            with self._db_lock:
                rows = self._db.execute(
                    "SELECT hind_low - actual_low FROM decisions WHERE"
                    " zone=? AND issued_ts>=? AND hind_low IS NOT NULL AND"
                    " actual_low IS NOT NULL AND excluded=''",
                    (name, int(now - self.margin_days * 86400))).fetchall()
            errs = [r[0] for r in rows]
        return tb_slab.error_margin(
            errs, self.margin_quantile, self.margin_min_n,
            self.margin_default, self.margin_max), len(errs)

    def _score_decisions(self, cycle_id, cs, ce):
        """Re-run each decision's model from its stored state with the heat
        and weather that actually happened; compare with the actual low."""
        ns = self._at(cs, self.night_start).timestamp()
        ce = ce.timestamp()
        with self._db_lock:
            rows = self._db.execute(
                "SELECT zone, issued_ts, state, params FROM decisions WHERE"
                " cycle_id=?", (cycle_id,)).fetchall()
        out = []
        for zone, issued, state, params in rows:
            steps = self._slab_steps(zone, issued, ce)
            if not steps or any(r["Tout"] is None for r in steps):
                continue
            sim = tb_slab.simulate(json.loads(params), json.loads(state),
                                   steps)
            hind = [a for (a, _), r in zip(sim, steps) if ns <= r["t"] < ce]
            act = tb_slab.robust_low(steps, ns, ce)
            added = sum(r["q"] for r in steps) * 100.0
            hl = min(hind) if hind else None
            why = None
            if self._has_excluded:
                try:
                    why = self._margin_exclusion(cycle_id, zone, issued, ce)
                except Exception as exc:  # noqa: BLE001
                    self.log("margin classify %s failed: %s" % (zone, exc),
                             level="WARNING")
            with self._db_lock:
                if self._has_excluded:
                    self._db.execute(
                        "UPDATE decisions SET added=?, hind_low=?,"
                        " actual_low=?, excluded=? WHERE cycle_id=? AND"
                        " zone=?",
                        (round(added, 1), None if hl is None
                         else round(hl, 2), act, why, cycle_id, zone))
                else:
                    self._db.execute(
                        "UPDATE decisions SET added=?, hind_low=?,"
                        " actual_low=? WHERE cycle_id=? AND zone=?",
                        (round(added, 1), None if hl is None
                         else round(hl, 2), act, cycle_id, zone))
                self._db.commit()
            if hl is not None and act is not None:
                out.append("%s added %.0f model %.1f act %.1f%s" % (
                    zone, added, hl, act,
                    " (not in margin: %s)" % why if why else ""))
        return out

    def _predict(self, kind):
        """Shadow only: predict each zone's no-heat morning low and log it."""
        if not self.predict_enabled or not self.live:
            return
        try:
            self._predict_inner(kind)
        except Exception as exc:  # noqa: BLE001
            self.log("predict failed: %s" % exc, level="WARNING")

    def _predict_inner(self, kind):
        live = self.live
        now = time.time()
        cs = live["cycle_start"]
        ce = cs + 86400
        m0 = ce - self.morning_hours * 3600
        if now >= m0:
            return
        step = tb_model.STEP
        t_now = int(now // step * step)
        parts = []
        for z in self.zones:
            name = z["name"]
            hist = self._zone_steps(
                name, now - self.predict_train_days * 86400, t_now)
            S, H, M = tb_model.filter_memory(hist)
            days = sum(1 for r in hist if r["T"] is not None) * step / 86400.0
            if days < self.predict_min_days or not hist or hist[-1]["T"] is None:
                parts.append("%s: training (%.1f d)" % (name, days))
                continue
            coef, n = tb_model.fit(hist, self.predict_lambda)
            if coef is None:
                parts.append("%s: no fit" % name)
                continue
            ok = tb_model.plausible(coef)
            persist = tb_model.robust_low(
                hist, cs - self.morning_hours * 3600, cs)
            future = tb_model.build_steps(
                [], self._weather_rows(t_now, ce), t_now, ce)
            tb_model.filter_memory(future, S, H)
            T0 = hist[-1]["T"]
            sim = tb_model.simulate(coef, T0, future, M)
            lows = [T for T, r in zip(sim, future) if m0 <= r["t"] < ce]
            if not lows or any(r["Tout"] is None for r in future):
                parts.append("%s: no forecast" % name)
                continue
            model = min(lows)
            w = self.predict_blend if persist is not None else 1.0
            pred = round(w * model + (1 - w) * (persist or 0.0), 2)
            live["zones"][name]["pred_low"] = pred
            slab = None
            if self.slab_enabled:
                try:
                    slab = self._slab_predict(z, now, t_now, ce, m0)
                except Exception as exc:  # noqa: BLE001
                    self.log("slab predict %s failed: %s" % (name, exc),
                             level="WARNING")
            with self._db_lock:
                self._db.execute(
                    "INSERT OR REPLACE INTO predictions (cycle_id, zone,"
                    " issued_ts, kind, t0, pred_low, persist_low, n_train,"
                    " plausible, coef, model_low, slab_low, slab_t)"
                    " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    (live["cycle_id"], name, int(now), kind, T0, pred,
                     persist, n, int(ok),
                     json.dumps(dict(zip(tb_model.NAMES,
                                         [round(c, 5) for c in coef]))),
                     round(model, 2),
                     round(slab[0], 2) if slab else None,
                     round(slab[1], 2) if slab else None))
                self._db.commit()
            parts.append("%s: %.1f (model %.1f, slab %s, now %.1f, last %s)%s"
                         % (name, pred, model,
                            "%.1f/Ts %.1f" % slab if slab else "-", T0,
                            persist, "" if ok else " IMPLAUSIBLE"))
        self._save_live()
        self._event(None, "predict", "%s %s no-heat morning low | %s" % (
            live["cycle_id"], kind, " | ".join(parts)))

    def _weather_rows(self, start_ts, end_ts):
        with self._db_lock:
            return self._db.execute(
                "SELECT hour_ts, temp, gti FROM weather_hourly WHERE"
                " hour_ts>=? AND hour_ts<? ORDER BY hour_ts",
                (int(start_ts) - 7200, int(end_ts) + 7200)).fetchall()

    def _score_predictions(self, cycle_id, ce):
        """Fill in actual morning lows; valid only if the zone got no heat
        after the prediction (heat would floor or lift the low)."""
        m0 = ce - self.morning_hours * 3600
        with self._db_lock:
            rows = self._db.execute(
                "SELECT zone, issued_ts, kind, pred_low, persist_low FROM"
                " predictions WHERE cycle_id=? ORDER BY issued_ts",
                (cycle_id,)).fetchall()
        actual = {}
        out = {}
        for zone, issued, kind, pred, persist in rows:
            if zone not in actual:
                actual[zone] = tb_model.robust_low(
                    self._zone_steps(zone, m0, ce), m0, ce)
            act = actual[zone]
            with self._db_lock:
                heated = self._db.execute(
                    "SELECT COUNT(*) FROM samples WHERE zone=? AND ts>=? AND"
                    " ts<? AND calling=1", (zone, issued, ce)).fetchone()[0]
                valid = int(act is not None and heated == 0)
                self._db.execute(
                    "UPDATE predictions SET actual_low=?, valid=? WHERE"
                    " cycle_id=? AND zone=? AND issued_ts=?",
                    (act, valid, cycle_id, zone, issued))
                self._db.commit()
            if zone not in out and act is not None:
                out[zone] = "%s pred %.1f act %.1f%s" % (
                    zone, pred, act, "" if valid else " (heated)")
        return list(out.values())

    # ============================================================== grade ==
    def _grade(self, live=None):
        own = live is None
        live = self.live if own else live
        if not live:
            return
        cs = dt.datetime.fromtimestamp(live["cycle_start"], self.tz)
        ce = cs + dt.timedelta(days=1)
        # End any session still open (shouldn't happen - window is earlier).
        for name, zs in live["zones"].items():
            if own and zs.get("session"):
                self._end_session(name, "grade", restore=True)
        om_hdh, _ = self._hdh(cs, ce)
        meas_hdh = self._measured_hdh(cs, ce)
        actual_hdh = meas_hdh if meas_hdh is not None else om_hdh
        hdh_src = "sensors" if meas_hdh is not None else "open-meteo"
        actual_solar = self._solar(cs, ce)
        night_start = self._at(cs, self.night_start)
        summary = []
        for z in self.zones:
            name = z["name"]
            zs = live["zones"].get(name)
            if not zs:
                continue
            low_end = ce
            if zs.get("carry_start"):
                # The dip that triggered a carried call is part of the night.
                low_end = max(ce, dt.datetime.fromtimestamp(
                    zs.get("carry_end") or time.time(), self.tz))
            low, floor_low, coverage = self._night_low(name, night_start,
                                                       low_end)
            delivered, unplanned = zs["delivered"], zs["unplanned"]
            unplanned_min = zs.get("unplanned_min", 0.0)
            needed = delivered + unplanned
            overshoot = False
            # the margin is a deliberate overshoot of target_low
            aim = self.target_low + (zs.get("margin") or 0.0)
            if (unplanned < self.unplanned_eps
                    and unplanned_min < self.unplanned_min_eps
                    and low is not None
                    and low > aim + self.overshoot_deadband):
                overshoot = True
                needed *= max(0.5, 1.0 - self.overshoot_frac_per_c *
                              (low - aim))
            k_before = self.k[name]
            k_after = k_before
            reasons = list(zs.get("invalid", []))
            if live.get("partial"):
                reasons.append("partial cycle")
            if actual_hdh is None:
                reasons.append("no weather actuals")
            elif actual_hdh < self.min_learn_hdh:
                reasons.append("HDH %.1f < %.1f" % (actual_hdh,
                                                    self.min_learn_hdh))
            if coverage < self.min_sample_coverage:
                reasons.append("night samples %.0f%%" % (coverage * 100))
            if overshoot and delivered < self.unplanned_eps:
                # We added nothing and the house stayed warm: it is coasting
                # on stored/solar heat. No information about k - don't learn.
                reasons.append("coasting (no heat added, low %.1f)" % low)
            learned = not reasons
            capacity_limited = zs.get("stop_reason") in ("max run",
                                                          "window end")
            if learned:
                # needed includes the backstop heat, so it is the zone's real
                # loss even when the charge was cut short by the window.
                k_obs = needed / actual_hdh
                if capacity_limited:
                    reasons.append("capacity-limited")
                k_new = k_before + self.learn_alpha * (k_obs - k_before)
                if k_before > 0:
                    lo = k_before * (1 - self.max_step_frac)
                    hi = k_before * (1 + self.max_step_frac)
                    k_new = min(max(k_new, lo), hi)
                k_after = min(max(k_new, z["k_min"]), z["k_max"])
                # The slab model sized today's charge, so a small delivery
                # says nothing about the zone's loss: only let backstop heat
                # raise the fallback k.
                if (zs.get("slab") and self._is_live(name)
                        and k_after < k_before):
                    k_after = k_before
                    reasons.append("slab-controlled: k held")
                self.k[name] = k_after
                self._save_k(name, k_after)
            reason = "; ".join(reasons) if reasons else (
                "overshoot" if overshoot else "ok")
            detail = {"overshoot": overshoot, "stop_reason": zs.get(
                "stop_reason"), "run_min": round(zs.get("run_min", 0), 1),
                "unplanned_min": round(unplanned_min, 1),
                "dry_run": not self._is_live(name), "coverage": round(coverage, 2),
                "hdh_src": hdh_src, "hdh_om": None if om_hdh is None
                else round(om_hdh, 1),
                "carried": bool(zs.get("carry_start"))}
            with self._db_lock:
                self._db.execute(
                    "INSERT OR REPLACE INTO cycles (cycle_id, zone, plan_hdh,"
                    " actual_hdh, budget, delivered, unplanned, needed,"
                    " morning_low, floor_low, k_before, k_after, learned,"
                    " reason, detail, plan_solar, actual_solar) VALUES"
                    " (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    (live["cycle_id"], name, live.get("plan_hdh"),
                     None if actual_hdh is None else round(actual_hdh, 1),
                     zs.get("budget"), round(delivered, 1),
                     round(unplanned, 1), round(needed, 1), low, floor_low,
                     round(k_before, 4), round(k_after, 4), int(learned),
                     reason, json.dumps(detail), live.get("plan_solar"),
                     actual_solar))
                self._db.commit()
            summary.append("%s: deliv=%.0f unpl=%.0f (%.0fmin) low=%s k %.3f->%.3f (%s)"
                           % (name, delivered, unplanned, unplanned_min, low,
                              k_before, k_after, reason))
            zs["last_grade"] = {"low": low, "floor_low": floor_low,
                                "k_before": round(k_before, 4),
                                "k_after": round(k_after, 4),
                                "reason": reason}
        self._kv_set("last_grade", {"cycle_id": live["cycle_id"],
                                    "actual_hdh": actual_hdh,
                                    "zones": {n: s.get("last_grade") for n, s
                                              in live["zones"].items()}})
        self._event(None, "grade", "%s actualHDH=%s (%s; open-meteo %s)"
                    " sun=%s | %s" % (
            live["cycle_id"], None if actual_hdh is None else
            round(actual_hdh, 1), hdh_src, None if om_hdh is None else
            round(om_hdh, 1), actual_solar, " | ".join(summary)))
        try:
            scored = self._score_predictions(live["cycle_id"],
                                             ce.timestamp())
            if scored:
                self._event(None, "predict_score", "%s | %s" % (
                    live["cycle_id"], " | ".join(scored)))
        except Exception as exc:  # noqa: BLE001
            self.log("prediction scoring failed: %s" % exc, level="WARNING")
        try:
            scored = self._score_decisions(live["cycle_id"], cs, ce)
            if scored:
                self._event(None, "decision_score", "%s | %s" % (
                    live["cycle_id"], " | ".join(scored)))
        except Exception as exc:  # noqa: BLE001
            self.log("decision scoring failed: %s" % exc, level="WARNING")
        self._prune()

    def _night_low(self, zone, start, end):
        with self._db_lock:
            rows = self._db.execute(
                "SELECT air, floor FROM samples WHERE zone=? AND ts>=? AND"
                " ts<?", (zone, int(start.timestamp()),
                          int(end.timestamp()))).fetchall()
        expected = max(1.0, (end - start).total_seconds() / self.sample_s)
        airs = [r[0] for r in rows if r[0] is not None]
        floors = [r[1] for r in rows if r[1] is not None]
        return (min(airs) if airs else None,
                min(floors) if floors else None,
                len(airs) / expected)

    def _prune(self):
        cutoff = int(time.time() - self.retention_days * 86400)
        with self._db_lock:
            self._db.execute("DELETE FROM samples WHERE ts<?", (cutoff,))
            self._db.execute("DELETE FROM weather_hourly WHERE hour_ts<?",
                             (cutoff,))
            self._db.execute("DELETE FROM forecast_snap WHERE issued_ts<?",
                             (cutoff,))
            self._db.commit()

    # ================================================================ tick ==
    def _tick(self, kwargs):
        t0 = time.time()
        with self._ctl:
            try:
                self._tick_inner()
            except Exception as exc:  # noqa: BLE001
                self.log("tick failed: %s" % exc, level="ERROR")
                self._set_problem("tick", True,
                                  "Thermal Battery tick crashed: %s" % exc)
            else:
                self._set_problem("tick", False)
        took = time.time() - t0
        if took > self.tick_s:
            self.log("slow tick: %.1fs (tick_s %d)" % (took, self.tick_s),
                     level="WARNING")

    def _tick_inner(self):
        live = self.live
        now = time.time()
        dt_min = 0.0
        if self._last_tick is not None:
            gap = now - self._last_tick
            if gap <= 3 * self.tick_s:
                dt_min = gap / 60.0
        self._last_tick = now

        cs, _ = self._cycle_bounds()
        if cs.strftime("%Y-%m-%d") != live["cycle_id"]:
            # Missed the daily callback (e.g. clock jump) - roll now.
            self._on_grade_time({})
            live = self.live

        away = self._is_away()
        backup = self._backup_on()
        if backup:
            self._backup_clear_since = None
            if now - (self._backup_seen_on or 0) >= 60:
                self._backup_seen_on = now
                self._kv_set("backup_last_on", now)
        elif self._backup_clear_since is None:
            self._backup_clear_since = self._backup_off_since(now)

        sup, sup_age = self._read(self.supply_entity)
        any_flow_long = False
        # half a tick of slack: ticks jitter, and a strict >= turned a 60 s
        # sample interval into 90 s
        do_sample = now - self._last_sample >= self.sample_s - self.tick_s / 2
        if do_sample:
            self._last_sample = now
        lux = (_num(self.get_state(self.lux_entity))
               if do_sample and self.lux_entity else None)
        outdoor = self._outdoor() if do_sample else None
        if outdoor is not None:
            self._last_outdoor = outdoor
        samples = []

        for z in self.zones:
            name = z["name"]
            zs = live["zones"][name]
            c = self._climate(z)
            ret, ret_age = self._read(z["return_entity"])
            if not c["available"]:
                self._set_problem("climate:" + name, True,
                                  "%s is unavailable." % z["climate"])
            else:
                self._set_problem("climate:" + name, False)
            calling = c["action"] == "heating"
            if calling:
                zs["last_call"] = now
            new_call = calling and zs["call_start"] is None
            if new_call:
                zs["call_start"] = now
            elif not calling:
                zs["call_start"] = None
            pz = self._carry_zone(name, calling, new_call,
                                  bool(zs["session"]), now)
            if c["available"]:
                sess = zs["session"]
                self._heat_watch(name, calling, c["air"],
                                 "probe" if sess and sess.get("probe")
                                 else bool(sess), now)
            flow_long = bool(calling and now - zs["call_start"]
                             >= self.sensor_stale_min * 60)
            any_flow_long = any_flow_long or flow_long
            self._stale_check(z["return_entity"], ret, ret_age, flow_long)
            sess = zs["session"]
            if sess and sess.get("probe") and calling and ret is not None:
                if sess.get("rmin") is None or ret < sess["rmin"]:
                    sess["rmin"] = ret
                if (not sess.get("front_at")
                        and ret - sess["rmin"] >= tb_slab.FRONT_RISE_C):
                    sess["front_at"] = now

            # --- heat accounting ---------------------------------------
            # All loop heat, flush and probes included: the slab model's
            # units (its state already holds heat before the last step).
            step0 = int(now // tb_slab.STEP * tb_slab.STEP)
            mark = zs.get("heat_mark")
            if not mark or mark[0] != step0:
                zs["heat_mark"] = [step0, zs.get("heat", 0.0)]
            if calling and dt_min > 0 and sup is not None and ret is not None:
                zs["heat"] = zs.get("heat", 0.0) + max(0.0, sup - ret) * dt_min
            if (calling and dt_min > 0 and sup is not None and ret is not None
                    and now - zs["call_start"] >= self.flush_min * 60):
                q = max(0.0, sup - ret) * dt_min
                if zs["session"] and zs["session"].get("probe"):
                    zs["probe_q"] = zs.get("probe_q", 0.0) + q
                elif zs["session"]:
                    zs["delivered"] += q
                elif pz is not None:
                    pz["unplanned"] += q
                else:
                    zs["unplanned"] += q
            if calling and dt_min > 0 and not zs["session"]:
                acc = pz if pz is not None else zs
                acc["unplanned_min"] = acc.get("unplanned_min", 0.0) + dt_min
            if zs["session"] and not zs["session"].get("probe"):
                zs["run_min"] += dt_min

            # --- validity for learning ----------------------------------
            if not away:
                self._invalidate(zs, "home mode")
            elif (not zs["session"] and not zs["restore"]
                  and c["setpoint"] is not None
                  and abs(c["setpoint"] - self.away_setpoint) > SP_TOL):
                self._invalidate(zs, "manual setpoint %.1f" % c["setpoint"])

            self._supervise_zone(z, zs, c, away, backup, now)

            if do_sample:
                samples.append((int(now), name, c["air"], self._floor(z),
                                c["setpoint"], int(calling), sup, ret,
                                int(bool(zs["session"])), self._blinds(z),
                                lux, int(away), outdoor))

        p = self.pending_grade
        if p:
            pce = p["cycle_start"] + 86400
            carrying = [n for n, s in p["zones"].items() if s.get("carry")]
            if not carrying and now >= pce + self.carry_grace_min * 60:
                self._finish_grade("calls done")
            elif now >= pce + self.carry_max_min * 60:
                self._finish_grade("cap; still calling %s" % carrying)
            else:
                self._kv_set("pending_grade", p)

        self._maybe_start_probes(away, backup, now)
        # Decide before sessions start, then re-decide through the window
        # (sun, forecast, backstop heat): live zones charge what it says.
        last = self.live.get("slab_ts")
        if (self.slab_enabled and self._in_window(now)
                and (not self.live.get("slab_decided") or last is None
                     or now - last >= self.slab_replan_min * 60)):
            replan = bool(self.live.get("slab_decided"))
            self.live["slab_decided"] = True
            self.live["slab_ts"] = now
            try:
                self._slab_decide(now, replan=replan)
            except Exception as exc:  # noqa: BLE001
                self.log("slab decision failed: %s" % exc, level="WARNING")
        self._maybe_start_sessions(away, backup, now)
        self._stale_check(self.supply_entity, sup, sup_age, any_flow_long)

        if samples:
            with self._db_lock:
                self._db.executemany(
                    "INSERT INTO samples (ts, zone, air, floor, setpoint,"
                    " calling, supply, ret, session, blinds, lux, away,"
                    " outdoor) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)", samples)
                self._db.commit()
        self._save_live()
        if do_sample or self._mqtt_dirty:
            self._mqtt_dirty = False
            self._publish_all()

    def _heat_watch(self, name, calling, air, planned, now):
        """Debounced start/stop push per zone. The first observation after
        startup only sets the baseline (no push)."""
        h = self._heat.get(name)
        if h is None:
            self._heat[name] = {"on": calling, "pend": None, "start": now,
                                "air0": air}
            return
        if calling == h["on"]:
            h["pend"] = None
            return
        if h["pend"] is None:
            h["pend"] = now
        if now - h["pend"] < self.heat_notify_debounce_s:
            return
        at = h["pend"]
        h["on"], h["pend"] = calling, None
        label = name.replace("_", " ").capitalize()
        out = ("" if self._last_outdoor is None
               else ", outdoor %.1f\u00b0C" % self._last_outdoor)
        if calling:
            h.update(start=at, air0=air)
            kind = ("probe" if planned == "probe" else
                    "planned charge" if planned else "backstop")
            msg = "%s started heating at %s (%s): air %s%s" % (
                label, time.strftime("%H:%M", time.localtime(at)), kind,
                _fmt_c(air), out)
            title = "Heating on: " + label
        else:
            mins = int(round((at - h["start"]) / 60.0))
            msg = "%s stopped heating at %s after %dh%02dm: air %s -> %s%s" \
                  % (label, time.strftime("%H:%M", time.localtime(at)),
                     mins // 60, mins % 60, _fmt_c(h["air0"]), _fmt_c(air),
                     out)
            title = "Heating off: " + label
        self.log("heat notify: " + msg)
        self._event(name, "heat_on" if calling else "heat_off", msg)
        if self.heat_notify:
            self._push(title, msg)

    def _invalidate(self, zs, reason):
        if reason not in zs["invalid"]:
            zs["invalid"].append(reason)

    def _stale_check(self, entity, val, age, flowing=True):
        """Unavailable => problem. Unchanged for too long => problem, but only
        while water is moving past the probe (HA drops identical MQTT
        payloads, so a stable reading in a still pipe is normal)."""
        frozen = flowing and age is not None and age > self.sensor_stale_min * 60
        bad = val is None or frozen
        self._set_problem(
            "sensor:" + entity, bad,
            "%s is %s." % (entity, "unavailable" if val is None else
                           "frozen (unchanged %.0f min while flowing)"
                           % ((age or 0) / 60)))

    # ============================================================ sessions ==
    def _in_window(self, now, min_left_min=0):
        ws, we = self.live.get("window_start"), self.live.get("window_end")
        if ws is None:
            return False
        return ws <= now < we - min_left_min * 60

    def _maybe_start_probes(self, away, backup, now):
        """Short call per zone in the lead-up to the window: the first
        minutes of return water read the slab (tb_slab dip)."""
        live = self.live
        ws = live.get("window_start")
        if (not self.probe_enabled or not away or backup or ws is None
                or not ws - self.probe_lead_min * 60 <= now < ws):
            return
        if (self._backup_clear_since is None or
                now - self._backup_clear_since < self.backup_cooldown_min * 60):
            return
        active = self._active_load()
        for z in self.zones:
            name = z["name"]
            zs = live["zones"][name]
            if zs.get("probed") or zs["session"] or zs["restore"]:
                continue
            last = zs.get("last_call")
            if last is not None and now - last < self.probe_recent_min * 60:
                zs["probed"] = True   # a recent call already read the slab
                self._event(name, "probe_skip", "called %.0f min ago"
                            % ((now - last) / 60.0))
                continue
            c = self._climate(z)
            if (c["setpoint"] is None
                    or abs(c["setpoint"] - self.away_setpoint) > SP_TOL):
                continue  # someone else is driving this zone
            add = self._added_load(z, zs)
            if active + add > self.max_load:
                continue
            if not self._dispatch_charge(
                    z, "probe", force=True,
                    ok=lambda t: ws - self.probe_lead_min * 60 <= t < ws):
                return
            # stamped at the write: `now` is the tick's start, which a slow
            # tick leaves minutes behind (override grace counts from here)
            t = self._time()
            zs["probed"] = True
            zs["session"] = {"start": t, "set_at": t, "probe": True}
            self._event(name, "probe_start", "until hot front (max %.0f min)"
                        % self.probe_max_min)
            active += add

    def _active_load(self):
        """Sum of `load` over zones running: our sessions (charge or probe)
        and owed restores (a late charge write can still land), plus zones
        calling on their own (backstop), so a start can't push total load
        past max_load."""
        return sum(z["load"] for z in self.zones
                   if self.live["zones"][z["name"]]["session"]
                   or self.live["zones"][z["name"]]["restore"]
                   or self.live["zones"][z["name"]]["call_start"] is not None)

    def _dispatch_charge(self, z, why, ok, force=False):
        """Send charge_setpoint -> True if sent. Right before the dispatch
        (after the journal save) occupancy is re-read and `ok(t)` checks
        the caller's time limits at a fresh time: the tick's `now` and
        occupancy snapshot can be minutes old (a slow tick), and once it's
        home/preheat bdl_modes owns the thermostats."""
        return self._apply(z, self.charge_setpoint, why, force=force,
                           gate=lambda: ok(self._time()))

    @staticmethod
    def _added_load(z, zs):
        """Load a start adds: none if the zone is already calling on its
        own (it's in _active_load already)."""
        return 0 if zs["call_start"] is not None else z["load"]

    @staticmethod
    def _target(zs):
        """Charge goal (C*min): the slab model's need when the zone has a
        slab decision, else the k budget."""
        s = zs.get("slab")
        if s:
            return s["need"]
        return zs["budget"] or 0

    @staticmethod
    def _remaining(zs):
        """Heat still to deliver. Slab: need minus all loop heat since the
        decision (flush and backstop heat included - the model counts it).
        Fallback: budget minus delivered + unplanned."""
        s = zs.get("slab")
        if s:
            return s["need"] - (zs.get("heat", 0.0) - s["base"])
        return (zs["budget"] or 0) - zs["delivered"] - zs["unplanned"]

    def _maybe_start_sessions(self, away, backup, now):
        live = self.live
        if self.dry_run and self._in_window(now) and not live.get(
                "dry_logged"):
            live["dry_logged"] = True
            self.log("[dry_run] window open: would charge %s" % {
                n: "%.0f (have %.0f)" % (s["budget"] or 0,
                                         s["delivered"] + s["unplanned"])
                for n, s in live["zones"].items()
                if not self._is_live(n)})
        if (not self._any_live() or not away or backup
                or live.get("plan_hdh") is None
                or not self._in_window(now, self.min_session_min)):
            return
        if (self._backup_clear_since is None or
                now - self._backup_clear_since < self.backup_cooldown_min * 60):
            return
        active = self._active_load()
        for z in self.zones:
            if not self._is_live(z["name"]):
                continue
            zs = live["zones"][z["name"]]
            if zs["session"] or zs["done"] or zs["restore"]:
                continue
            remaining = self._remaining(zs)
            if (not zs.get("capped")
                    and remaining <= (self.min_charge if zs.get("slab")
                                      else 0)):
                zs["done"] = True
                zs["stop_reason"] = zs["stop_reason"] or "no need"
                continue
            if zs["run_min"] >= z["max_run_min"]:
                continue
            c = self._climate(z)
            if (c["setpoint"] is None
                    or abs(c["setpoint"] - self.away_setpoint) > SP_TOL):
                continue  # someone else is driving this zone
            add = self._added_load(z, zs)
            if active + add > self.max_load:
                continue
            if not self._dispatch_charge(
                    z, "charge start, need %.0f" % remaining,
                    ok=lambda t: self._in_window(t, self.min_session_min)):
                return
            t = self._time()  # the write's time, see _maybe_start_probes
            zs["session"] = {"start": t, "set_at": t}
            self._event(z["name"], "session_start",
                        "budget=%.0f target=%.0f remaining=%.0f (%s)"
                        % (zs["budget"] or 0, self._target(zs), remaining,
                           "slab" if zs.get("slab") else "k fallback"))
            active += add

    # ========================================================== tank boost ==
    # kv "tank_boost", written before every ECO-0600 write:
    #   owe        a raise was (or may have been) sent: a restore is owed
    #   entity, normal   what to restore (config changes can't strand it)
    #   raise      [value, ts] of the last raise sent
    #   restoring  restore in progress (blocks any raise)
    #   restore_ts last restore sent in this restore (None = send one now)
    #   restore_since / alerted   unresolved-restore alerting (once)
    #   dispatched a normal command went out in this restore (handoff:
    #              quiesced only needs this; the debt needs the settle)
    #   verify     "pair": the debt clears only on a current HBX poll that
    #              shows target, MIN and MAX at normal (any debt from a
    #              raise of ours, or found with min/max visible);
    #              "legacy": target only (pre-kv debt, or an unowned value
    #              found on an integration without min/max). Missing = pair.
    #   s2         2nd-stage tracking {both, since, nb_from, nb_last}
    # The HBX integration's state shows a written value optimistically for
    # max(2 x scan interval, 120 s). Its attributes (hass_hbxcontrols >=
    # 2.7.0) never do: polled_target, hot_tank_min_temp and
    # hot_tank_max_temp are the values of one poll, and data_acquired_at
    # is when that poll's device request started - never later than the
    # moment the cloud read them. The service writes MIN and MAX
    # separately and the state is the controller's computed target, so a
    # pair restore needs all three at normal in a snapshot acquired
    # restore_settle_min after the last write (when it was acquired - not
    # when it was published or when we look at it), and no boost runs
    # without them. Both times are the integration's (HA's clock):
    # last_target_write holds the last write of each kind (target = the
    # MIN+MAX pair, min, max): its sequence number, when it was dispatched
    # (written_at), its value and outcome (ok: True accepted, False
    # rejected, None in flight); target_write_seq counts writes (restarts
    # with HA). The app notes the counter before each write it sends; a
    # restore is acknowledged only when all three kinds carry an accepted
    # write of the normal value numbered past it, so the confirmation
    # never compares the AppDaemon clock with HA's and never rests on an
    # older write's stamp.
    def _time(self):
        return time.time()

    def _hbx_fresh(self, attrs, now):
        """-> acquisition epoch of the HBX snapshot in these attributes if
        it is current (<= 2 polls old), else None."""
        ts = _parse_iso((attrs or {}).get("data_acquired_at"))
        if ts is None or not -60 <= now - ts <= 2 * self.hbx_poll_s:
            return None
        return ts

    def _tank_read(self, entity, now):
        """-> {cur, lo, hi, fresh, mm}: polled target and hot-tank min/max
        settings (one snapshot), its acquisition epoch if current (None =
        stale/unknown), and whether the integration has the snapshot at
        all (mm). Without it (older integration) cur is the state."""
        st = self.get_state(entity, attribute="all") or {}
        at = st.get("attributes") or {}
        mm = all(k in at for k in SNAPSHOT_ATTRS)
        return {"cur": _num(at.get("polled_target") if mm
                            else st.get("state")),
                "lo": _num(at.get("hot_tank_min_temp")),
                "hi": _num(at.get("hot_tank_max_temp")),
                "fresh": self._hbx_fresh(at, now) if mm else None,
                "writes": _writes(at.get("last_target_write")) if mm
                else {},
                "wseq": _seq(at.get("target_write_seq")) if mm else None,
                "mm": mm}

    def _our_writes(self, r):
        """The integration's write records numbered past the counter noted
        just before our last write (None: no counter noted)."""
        mine = _seq(self._tb.get("wseq"))
        if mine is None:
            return None
        return {k: w for k, w in (r.get("writes") or {}).items()
                if w["seq"] > mine}

    def _last_write_at(self, r):
        """Dispatch time (HA clock) of the latest write since ours, or
        None if there's none we can tie to ours."""
        ours = self._our_writes(r)
        ts = [w["at"] for w in (ours or {}).values() if w["at"] is not None]
        return max(ts) if ts else None

    def _restore_ack(self, r, normal):
        """-> dispatch time (HA clock) of the latest of our restore writes
        if every kind (target, MIN, MAX) carries an accepted write of
        `normal` numbered past the noted counter; else None (failed, in
        flight, unknown, someone else's value, or an older write)."""
        ours = self._our_writes(r)
        if ours is None:
            return None
        ts = []
        for k in WRITE_KINDS:
            w = ours.get(k)
            if (w is None or w["ok"] is not True or w["at"] is None
                    or w["value"] is None
                    or abs(w["value"] - normal) >= TANK_TOL):
                return None
            ts.append(w["at"])
        return max(ts)

    def _tank_at(self, r, value, pair=True):
        """True when target, min and max all read `value` on a current
        poll. Without min/max (older integration) only a legacy debt
        (pair=False) can be checked, on the target alone."""
        if pair and not r["mm"]:
            return False
        vals = [r["cur"]] + ([r["lo"], r["hi"]] if r["mm"] else [])
        return (all(v is not None and abs(v - value) < TANK_TOL
                    for v in vals)
                and (r["fresh"] is not None or not r["mm"]))

    def _tank_complete(self, r):
        """A current poll with target, MIN and MAX all readable."""
        return bool(r["mm"] and r["fresh"] is not None
                    and None not in (r["cur"], r["lo"], r["hi"]))

    def _tb_load(self):
        st = self._kv_get("tank_boost")
        if st is None:
            st = {"owe": False}
            old = self._kv_get("live") or {}
            if old.get("boost_active"):
                # pre-kv versions kept the debt in live
                st.update(owe=True, entity=self.boost_entity,
                          normal=self.boost_normal, verify="legacy")
        if st.get("owe") and not st.get("entity"):
            self.log("tank restore owed but no target entity on record;"
                     " dropping it", level="ERROR")
            st = {"owe": False, "s2": st.get("s2")}
        if st.get("owe") and st.get("alerted"):
            # alerted before the reload: keep the incident open silently so
            # confirmation sends "recovered" and nothing re-alerts
            self._problems["tank_restore"] = self._restore_msg(st, None)
        st.setdefault("s2", None)
        return st

    def _tb_save(self):
        self._kv_set("tank_boost", self._tb)

    def _tb_save_soft(self):
        """For restore paths: a failed save must not stop a normal
        command going out (it is safe to send without a record)."""
        try:
            self._tb_save()
        except Exception as exc:  # noqa: BLE001
            self.log("tank state save failed: %s" % exc, level="ERROR")

    def _restore_msg(self, st, cur, r=None):
        if (r is not None and not r.get("mm")
                and st.get("verify", "pair") != "legacy"):
            return ("ECO-0600 tank target %s: can't verify the restore to"
                    " %.1f - the HBX integration no longer shows hot tank"
                    " MIN/MAX (operator handoff needed)"
                    % (st.get("entity"), float(st.get("normal") or 0)))
        return ("ECO-0600 tank target %s is %s, can't restore it to %.1f"
                % (st.get("entity"), "unavailable" if cur is None
                   else "%.1f" % cur, float(st.get("normal") or 0)))

    def _tank_reconcile(self, now):
        """Startup, before anything else: send back a target we may have
        left raised. Every start re-sends it - an earlier send may have
        been overtaken by a late raise."""
        st = self._tb
        self._reconcile_pending = False
        if st.get("owe"):
            self.log("startup: tank target restore owed (%s -> %.1f)"
                     % (st.get("entity"), float(st.get("normal"))),
                     level="WARNING")
            self._begin_restore(now)
            self._restore_step(now)
            return
        if self.boost_enabled:
            # look for a boosted target with no record of ours; stays
            # pending (quiesced false, no boost) until the target reads
            self._reconcile_pending = True
            self._check_unowned(now)

    def _check_unowned(self, now):
        """Stays pending (no boost, not quiesced) until a trustworthy read:
        with the min/max attributes present, a current poll with all three
        values; on an older integration, a readable target."""
        r = self._tank_read(self.boost_entity, now)
        if r["mm"]:
            if not self._tank_complete(r):
                return
        elif r["cur"] is None:
            return
        top = max(v for v in (r["cur"], r["lo"], r["hi"]) if v is not None)
        if top > self.boost_normal + TANK_TOL:
            # restore intent first: if it can't be persisted the check
            # stays pending (no boost, not quiesced) and runs again
            try:
                self._tb.update(owe=True, entity=self.boost_entity,
                                normal=self.boost_normal,
                                verify="pair" if r["mm"] else "legacy")
                self._begin_restore(now, strict=True)
                self._reconcile_pending = False
            except Exception as exc:  # noqa: BLE001
                self.log("can't record tank restore (check stays pending):"
                         " %s" % exc, level="ERROR")
            self.log("%s reads %.1f (min %s, max %s; normal %.1f) with no"
                     " boost of ours on record - restoring"
                     % (self.boost_entity, r["cur"], r["lo"], r["hi"],
                        self.boost_normal), level="WARNING")
            try:
                self._event(None, "tank_unowned_boost", "%.1f" % top)
            except Exception as exc:  # noqa: BLE001
                self.log("event write failed: %s" % exc, level="ERROR")
            self._restore_step(now)
            return
        self._reconcile_pending = False

    def _begin_restore(self, now, strict=False):
        """strict: raise if the state can't be saved (the unowned check
        keeps itself pending then); otherwise a failed save never stops
        the restore."""
        st = self._tb
        if not st.get("restoring"):
            st.update(restoring=True, restore_since=now, alerted=False)
        st["restore_ts"] = None     # always send a fresh normal command
        st["dispatched"] = False
        if strict:
            self._tb_save()
        else:
            self._tb_save_soft()

    def _terminate_restore(self, now):
        """Dispatch only; the debt stays and the next start re-sends and
        confirms."""
        self._begin_restore(now)
        self._tb["restore_ts"] = now
        self._tb_save_soft()
        self._set_tank_target(self._tb["entity"], float(self._tb["normal"]),
                              "restore (terminate)")
        self._tb["dispatched"] = True
        self._tb_save_soft()

    def _restore_step(self, now):
        """Send the normal target (first call, then every TANK_RETRY_S while
        it doesn't read normal); clear the debt only on a normal read taken
        restore_settle_s after the last raise and the last restore."""
        st = self._tb
        normal = float(st["normal"])
        try:
            r = self._tank_read(st["entity"], now)
        except Exception as exc:  # noqa: BLE001
            self.log("tank target read failed: %s" % exc, level="WARNING")
            r = {"cur": None, "lo": None, "hi": None, "fresh": None,
                 "writes": {}, "wseq": None, "mm": True}
        cur = r["cur"]
        pair = st.get("verify", "pair") != "legacy"
        ok = self._tank_at(r, normal, pair)
        sent = st.get("restore_ts")
        raised = (st.get("raise") or [None, 0])[1]
        settled = False
        ack = self._restore_ack(r, normal) if r["mm"] else None
        if ok and sent is not None:
            if r["mm"]:
                # one clock (HA's): target, MIN and MAX each carry an
                # accepted write of normal numbered past ours, and the
                # snapshot was acquired restore_settle after the latest of
                # them. Failed, in-flight, missing or older writes (HA
                # restarted, counter not past ours) = not confirmed.
                last = self._last_write_at(r)
                settled = bool(ack is not None and last is not None
                               and r["fresh"] >= max(ack, last)
                               + self.restore_settle_s)
            else:
                # legacy debt, old integration
                settled = now >= max(sent, raised) + self.restore_settle_s
        if settled:
            self._event(None, "tank_restore", "confirmed %.1f" % cur)
            self._tb = {"owe": False, "s2": st.get("s2")}
            self._tb_save_soft()
            try:
                self._set_problem("tank_restore", False)
            except Exception as exc:  # noqa: BLE001
                self.log("recovery notice failed: %s" % exc, level="ERROR")
            return
        if sent is None or ((not ok or (r["mm"] and ack is None))
                            and now - sent >= TANK_RETRY_S):
            # not normal, or our restore isn't acknowledged on every field
            # (rejected, still in flight, never recorded - e.g. HA
            # restarted): send again
            st["restore_ts"] = now
            self._tb_save_soft()
            try:
                self._set_tank_target(st["entity"], normal, "restore")
                if not st.get("dispatched"):
                    st["dispatched"] = True
                    self._tb_save_soft()
            except Exception as exc:  # noqa: BLE001
                # it may still land; read-back decides, retry in 5 min
                self.log("tank restore write failed: %s" % exc,
                         level="ERROR")
        try:
            # alert: still not normal restore_alert_s in, or not confirmed
            # restore_alert_s after it could have been (+ problem hold)
            el = now - float(st.get("restore_since") or now)
            if ((el >= self.restore_alert_s and not ok)
                    or el >= self.restore_alert_s + self.restore_settle_s):
                msg = self._restore_msg(st, cur, r)
                if st.get("alerted"):
                    self._problems["tank_restore"] = msg
                else:
                    self._set_problem("tank_restore", True, msg)
                    if "tank_restore" in self._problems:
                        st["alerted"] = True
                        self._tb_save_soft()
        except Exception as exc:  # noqa: BLE001
            self.log("restore alert failed: %s" % exc, level="ERROR")

    # ------------------------------------------------- 2nd-stage timing --
    # The ECO-0600's backup lag runs from its call of the second HP stage.
    # The HBX cloud feed can't time that (its polls are cloud data, not
    # proof the stage data is current), so the stage is timed from the
    # Arctic units' own water pumps via hass-macon (local push, ~1 Hz):
    # the pump of a called unit starts within ~30 s of the relay. "Both
    # pumps on" = 2nd stage on.
    #
    # Only observations count: a state_changed event (its old and new
    # value, at the time HA recorded the change), or a read at startup.
    # s2 = {both, since, nb_from, nb_last}: since is the start of the
    # current/last both-on spell (a lower bound), nb_from..nb_last the
    # not-both run being watched. A not-both run moves the start only
    # once it has been observed continuously, with valid data, for
    # stage_off_confirm_s: an unknown reading (HA link down, a unit link
    # off, a pump neither on nor off) ends the run, and a run that ended
    # unconfirmed keeps the previous start. Until a run is confirmed the
    # previous start (and its capped budget) stays in force. Unknown
    # previous start = no boost.
    def _stage_listen(self):
        for e in self.stage_pumps + self.stage_links:
            self.listen_state(self._on_stage_change, e)
        self.listen_event(self._on_plugin, "plugin_stopped")
        self.listen_event(self._on_plugin, "plugin_started")
        now = self._time()
        # the app wasn't watching until now: whatever run was open ends,
        # and the relays' off-watch / observed transition start over (the
        # cap itself is kept)
        self._stage_observe(now, None)
        self._stage_save(r_nb=None)
        comp = self._stage_comp()
        run_from = None
        if comp is False:
            # HA kept watching while the app was down: the pumps and links
            # have been in their current states since their last change
            # (the latest change of any of them; unknown -> now)
            tss = [_parse_iso(self.get_state(e, attribute="last_changed"))
                   for e in self.stage_pumps + self.stage_links]
            run_from = (now if any(ts is None for ts in tss)
                        else min(now, max(tss)))
        self._stage_observe(now, comp, run_from)
        s2 = self._tb.get("s2") or {}
        self.log("tank boost: stage tracking started (stage2=%s, since=%s)"
                 % (s2.get("both"), s2.get("since")))

    def _stage_comp(self, override=None):
        """-> True (all pumps on), False (not all on), None (can't tell:
        no pumps configured, HA link down, a pump or unit link not
        reporting)."""
        if self._ha_down or not self.stage_pumps:
            return None
        ov = override or {}

        def val(e):
            return str(ov[e] if e in ov else self.get_state(e))
        if any(val(e) != "on" for e in self.stage_links):
            return None
        pumps = [val(e) for e in self.stage_pumps]
        if any(p not in ("on", "off") for p in pumps):
            return None
        return all(p == "on" for p in pumps)

    def _event_time(self, entity, now):
        """When HA recorded the entity's last change, if plausible."""
        try:
            ts = _parse_iso(self.get_state(entity, attribute="last_changed"))
        except Exception:  # noqa: BLE001
            ts = None
        if ts is None or not now - 300 <= ts <= now:
            return now
        return ts

    def _on_stage_change(self, entity, attribute, old, new, kwargs):
        try:
            now = self._time()
            t = self._event_time(entity, now)
            # the state just before the change, then the new one
            self._stage_observe(t, self._stage_comp({entity: old}))
            self._stage_observe(t, self._stage_comp())
        except Exception as exc:  # noqa: BLE001
            self.log("stage tracking failed: %s" % exc, level="ERROR")

    def _on_plugin(self, event, data, kwargs):
        """AppDaemon 4.5 stops this app when its HA link fails and starts
        it again (initialize, fresh state) when it's back; this covers the
        moments in between: the link going down ends any not-both run
        being watched."""
        self._ha_down = event == "plugin_stopped"
        if self._ha_down:
            self.log("HA link down: stage tracking paused", level="WARNING")
            try:
                self._stage_observe(self._time(), None)
            except Exception as exc:  # noqa: BLE001
                self.log("stage tracking failed: %s" % exc, level="ERROR")

    def _off_confirmed(self, s2):
        f, last = s2.get("nb_from"), s2.get("nb_last")
        return (f is not None and last is not None
                and float(last) - float(f) >= self.stage_off_confirm_s)

    def _s2_next(self, s2, t, comp, run_from=None):
        """Advance the stage record by one observation (comp None =
        unknown) at time t."""
        s2 = dict(s2 or {})
        both = s2.get("both")

        def close():
            # end the open not-both run; only a confirmed one moves the
            # start (to its last observation - a lower bound)
            if self._off_confirmed(s2):
                s2["since"] = float(s2["nb_last"])
            s2["nb_from"] = s2["nb_last"] = None

        if comp is None:
            if both is False:
                close()
        elif comp:
            if both is False:
                close()
            s2["both"] = True
        else:
            if both is not False or s2.get("nb_from") is None:
                start = t if run_from is None else min(float(run_from), t)
                s2["nb_from"], s2["nb_last"] = start, t
            else:
                s2["nb_last"] = max(t, float(s2.get("nb_last") or t))
            s2["both"] = False
        return s2

    def _stage_observe(self, t, comp, run_from=None):
        st = self._tb
        s2 = self._s2_next(st.get("s2"), t, comp, run_from)
        if s2 != (st.get("s2") or {}):
            st["s2"] = s2
            self._tb_save_soft()

    def _hbx_stage(self, now):
        """-> earliest start bound from the HBX relay binary sensors when
        HA shows both on, else None; raises ValueError when they can't be
        read. Only ever an extra earlier bound: their states are published
        apart from data_acquired_at, so they never count as a sample."""
        if not self.stage_relays:
            return None
        sts = [self.get_state(e, attribute="all") or {}
               for e in self.stage_relays]
        vals = [s.get("state") for s in sts]
        if any(v not in ("on", "off") for v in vals):
            raise ValueError("HBX stage relays %s" % vals)
        if not all(v == "on" for v in vals):
            return None
        lcs = [_parse_iso(s.get("last_changed")) for s in sts]
        if any(ts is None or ts > now + 60 for ts in lcs):
            raise ValueError("HBX stage relay times %s" % lcs)
        # HA's last_changed is when the snapshot showing the relays on was
        # published: acquired up to a poll's latency earlier, and the relay
        # closed after the previous poll was acquired, another poll back.
        return max(lcs) - 2 * self.hbx_poll_s

    def _hbx_relays(self, now):
        """-> (relays_both_on, acquisition time (HA clock)) of the current
        HBX snapshot, read from ONE state object: the tank target's
        polled_relays and data_acquired_at come from the same poll. None
        when it can't be trusted (stale, missing, or a relay unreadable).
        (False, None) when relays aren't used."""
        if not self.stage_relay_keys:
            return False, None
        try:
            at = (self.get_state(self.boost_entity, attribute="all")
                  or {}).get("attributes") or {}
            acq = self._hbx_fresh(at, now)
            pr = at.get("polled_relays")
            if acq is None or not isinstance(pr, dict):
                return None
            vals = [pr.get(k) for k in self.stage_relay_keys]
            if any(not isinstance(v, bool) for v in vals):
                return None
            return all(vals), acq
        except Exception as exc:  # noqa: BLE001
            self.log("stage cross-check: %s" % exc, level="DEBUG")
            return None

    def _stage_save(self, **kw):
        """Persist the cap/relay fields only (pump fields move on
        observations, never on ticks)."""
        cur = dict(self._tb.get("s2") or {})
        new = dict(cur, **kw)
        if new != cur:
            self._tb["s2"] = new
            self._tb_save_soft()

    def _stage(self, now):
        """-> ("on", start) / ("off", None) / None (no boost).

        cap is the earliest start bound established for the stage-2
        episode in progress (persisted, survives reloads and the two
        sources disagreeing). Each answer only moves it earlier. It is
        released only by an observed end of the episode: the pumps off,
        confirmed (>= stage_off_confirm_s continuously, valid data) AND
        the HBX relays, read from a current snapshot, continuously not
        both on for as long. A stale/unreadable HBX is a gap: no boost,
        the relay-off watch starts over, the cap stays. The relays' time
        (minus a poll) is only ever an earlier bound, or a start of its
        own after a fresh off->on was seen - never a fresh budget from a
        cached 'on'."""
        s2 = dict(self._tb.get("s2") or {})
        cap = s2.get("cap")
        cap = None if cap is None else float(cap)
        comp = self._stage_comp()
        if comp is None:
            self._mm_since = None
            return None
        rel = self._hbx_relays(now)
        if rel is None:
            # a gap: the off-watch starts over; a known relay start stays
            # (if they cycled unseen it's only earlier than the real one)
            self._mm_since = None
            self._stage_save(r_nb=None)
            return None
        relays_on, acq = rel
        r_nb = _relay_run(s2.get("r_nb"))
        r_on = _num(s2.get("r_on"))
        hbx_start = None
        if relays_on:
            if r_nb is not None:
                # observed off->on: they closed after the last not-both
                # sample was acquired
                r_on = r_nb[1] if r_on is None else min(r_on, r_nb[1])
            r_nb = None
            try:
                hbx_start = self._hbx_stage(now)
            except ValueError as exc:
                self.log("stage cross-check: %s" % exc, level="DEBUG")
                self._mm_since = None
                self._stage_save(r_on=r_on)
                return None
            if r_on is not None:
                hbx_start = (r_on if hbx_start is None
                             else min(r_on, hbx_start))
        elif self.stage_relay_keys:
            r_on = None
            # the not-both run is counted in distinct HBX samples (their
            # acquisition times, HA's clock), not in ticks: a snapshot held
            # unchanged is one observation however long it's looked at. A
            # sample more than 2 polls after the previous one (missed
            # polls), or earlier, starts the run over.
            if (r_nb is None or acq < r_nb[1]
                    or acq - r_nb[1] > 2 * self.hbx_poll_s):
                r_nb = [acq, acq, 1]
            elif acq > r_nb[1]:
                r_nb = [r_nb[0], acq, r_nb[2] + 1]
        else:
            r_on, r_nb = None, None
        if not self.stage_relay_keys:
            relay_off_conf = True
        else:
            # >= 2 distinct samples, current and valid, relays not both
            # on, acquired >= stage_off_confirm_s apart
            relay_off_conf = (r_nb is not None and r_nb[2] >= 2
                              and r_nb[1] - r_nb[0]
                              >= self.stage_off_confirm_s)
        # the state_changed callback may not have run yet for what the
        # cache already shows: apply it (unsaved) the same way
        p2 = self._s2_next(self._tb.get("s2"), now, comp)
        pump_off = comp is False and self._off_confirmed(p2)
        if pump_off and relay_off_conf:
            self._mm_since = None
            self._stage_save(cap=None, r_nb=r_nb, r_on=r_on)
            return ("off", None)
        bounds = []
        since = p2.get("since")
        if not pump_off and since is not None:
            bounds.append(float(since))
        if cap is not None:
            bounds.append(cap)
        if relays_on and hbx_start is not None and (bounds
                                                    or r_on is not None):
            bounds.append(min(hbx_start, now))
        mismatch = relays_on and not comp
        if mismatch:
            if self._mm_since is None:
                self._mm_since = now
        else:
            self._mm_since = None
        if (not pump_off and since is None and cap is None) or not bounds:
            # no trustworthy start
            self._stage_save(r_nb=r_nb, r_on=r_on)
            return None
        start = min(bounds)
        self._stage_save(cap=start, r_nb=r_nb, r_on=r_on)
        if mismatch and now - self._mm_since > self.stage_mismatch_s:
            return None     # the cloud says stage 2, the pumps don't
        return ("on", start)

    def _lag_left(self, now, stage):
        """-> seconds until the ECO-0600 backup lag can expire, or None if
        the stage, the lag or its unit can't be trusted. The ECO's call
        may come up to stage_start_delay_min before the pumps show it."""
        if stage is None or not self.lag_entity:
            return None
        s = self.get_state(self.lag_entity, attribute="all") or {}
        lag = _num(s.get("state"))
        unit = (s.get("attributes") or {}).get("unit_of_measurement")
        if lag is None or lag <= 0 or unit not in LAG_UNITS:
            return None
        if stage[0] == "off":
            return lag * 60 - self.stage_delay_s
        return stage[1] - self.stage_delay_s + lag * 60 - now

    def _boost_want(self, now):
        """-> the tank target to ask for, or None (no boost). Any failed
        or unusable read makes the boost ineligible."""
        live = self.live
        if not (self.boost_enabled and live and self._is_away()
                and self._backup_off(now) and self._in_window(now)
                and any(zs["session"] and not zs["session"].get("probe")
                        and zs.get("capped")
                        for zs in live["zones"].values())):
            return None
        left = self._lag_left(now, self._stage(now))
        # over (restore sent) restore_margin before the lag can expire,
        # even if the next tick is a full tick_s away
        if left is None or left <= self.restore_margin_s + self.tick_s:
            return None
        r = self._tank_read(self.boost_entity, now)
        if not self._tank_complete(r):
            return None     # can't verify a restore: target, MIN, MAX
        tank, age = self._read(self.boost_tank_entity)
        if tank is None or age is None or age >= 900:
            return None
        want = max(self.boost_normal, min(self.boost_temp,
                                          tank + self.boost_ahead))
        return want if want > self.boost_normal + TANK_TOL else None

    def _boost_unsafe(self, now):
        """While a boost of ours is out: -> why it must be restored now,
        or None. Judged on what the ECO reports, not what we asked for:
        - the target more than max_ahead_c (+ 2 x tolerance) above the
          tank (the backup differential watches that gap);
        - on a poll taken after the optimistic display of our last write
          ended: MIN != MAX (a half-applied write), or anything above
          our last command (an earlier, higher raise landed late)."""
        st = self._tb
        r = self._tank_read(st["entity"], now)
        if r["fresh"] is None:
            return None     # nothing current; _boost_want ends the boost
        vals = [v for v in (r["cur"], r["lo"], r["hi"]) if v is not None]
        if not vals:
            return None
        top = max(vals)
        tank, age = self._read(self.boost_tank_entity)
        if (tank is not None and age is not None and age < 900
                and top - tank > self.boost_ahead + 2 * TANK_TOL):
            return "target %.1f is %.1f above tank %.1f" % (
                top, top - tank, tank)
        last = st.get("raise")
        # past the optimistic display of the last write, on HA's clock
        wat = self._last_write_at(r)
        if not last or wat is None or r["fresh"] < wat + self.hbx_ttl_s:
            return None
        if (r["lo"] is not None and r["hi"] is not None
                and abs(r["lo"] - r["hi"]) > TANK_TOL):
            return "MIN %.1f / MAX %.1f split" % (r["lo"], r["hi"])
        if top > float(last[0]) + TANK_TOL:
            return "reads %.1f, last asked %.1f (late raise)" % (
                top, float(last[0]))
        return None

    def _tank_tick(self, kwargs):
        with self._tank_lock:
            try:
                self._tank_boost(self._time())
            except Exception as exc:  # noqa: BLE001
                self.log("tank boost failed: %s" % exc, level="ERROR")

    def _tank_boost(self, now):
        """Restore first and on its own; then (re)evaluate the boost; then
        keep watching the stage-2 sources (every tick, whatever path the
        boost took, so the relay-off watch sees every HBX poll)."""
        try:
            self._tank_boost_step(now)
        finally:
            try:
                self._stage(now)
            except Exception as exc:  # noqa: BLE001
                self.log("stage watch: %s" % exc, level="DEBUG")

    def _tank_boost_step(self, now):
        st = self._tb
        if st.get("restoring"):
            self._restore_step(now)
            return
        if self._reconcile_pending:
            self._check_unowned(now)
            if self._reconcile_pending or self._tb.get("restoring"):
                return
        if st.get("owe"):
            try:
                why = self._boost_unsafe(now)
            except Exception as exc:  # noqa: BLE001
                why = "safety check failed: %s" % exc
            if why:
                self.log("tank boost: protective restore (%s)" % why,
                         level="WARNING")
                self._begin_restore(now)
                self._restore_step(now)
                try:
                    self._event(None, "tank_protect", why)
                except Exception as exc:  # noqa: BLE001
                    self.log("event write failed: %s" % exc, level="ERROR")
                return
        try:
            want = self._boost_want(now)
        except Exception as exc:  # noqa: BLE001
            self.log("tank boost check failed: %s" % exc, level="WARNING")
            want = None
        if want is None:
            if st.get("owe"):
                self._begin_restore(now)
                self._restore_step(now)
            return
        last = st.get("raise")
        # a lower request (tank falling) narrows the tank/target gap the
        # backup differential watches: send it now. Only upward steps are
        # limited to one per TANK_RETRY_S.
        lower = bool(st.get("owe") and last
                     and want < float(last[0]) - TANK_TOL)
        if (st.get("owe") and last and not lower
                and now - last[1] < TANK_RETRY_S):
            return    # at most one upward raise per TANK_RETRY_S
        cur, _ = self._read(self.boost_entity)
        if (st.get("owe") and not lower and cur is not None
                and abs(cur - want) < (TANK_TOL if want >= self.boost_temp
                                       else 1.0)):
            return    # close enough while stepping up
        # intent first: a crash or a late landing still gets restored
        st.update(owe=True, entity=self.boost_entity,
                  normal=self.boost_normal, verify="pair")
        st["raise"] = [want, now]
        self._tb_save()
        self._set_tank_target(self.boost_entity, want, "tank %s" % (
            "-" if cur is None else "now %.1f" % cur))

    def _set_tank_target(self, entity, value, why):
        # note the integration's write counter first: only a stamp past it
        # can confirm what follows (None = unknown -> never confirms)
        try:
            at = (self.get_state(entity, attribute="all")
                  or {}).get("attributes") or {}
            self._tb["wseq"] = _seq(at.get("target_write_seq"))
        except Exception:  # noqa: BLE001
            self._tb["wseq"] = None
        self._tb_save_soft()
        self.call_service("number/set_value", entity_id=entity,
                          value=round(value, 1))
        self._event(None, "tank_target", "%.1f (%s)" % (value, why))

    def _tank_settling(self):
        """A normal command is out and nothing will raise again; only the
        read-back settle is left."""
        tb = self._tb or {}
        return bool(tb.get("owe") and tb.get("restoring")
                    and tb.get("dispatched"))

    def _quiesced(self):
        """Handoff signal for bdl_modes (thermostat writes): sessions and
        setpoint restores done, and the tank restore at least dispatched.
        The tank debt itself clears only after the settle
        (tank_restore_settling / tank_restore_owed)."""
        live = self.live or {"zones": {}}
        tb = self._tb or {}
        return (not self._is_away()
                and not any(s["session"] for s in live["zones"].values())
                and not any(s["restore"] for s in live["zones"].values())
                and (not tb.get("owe") or self._tank_settling())
                and not self._reconcile_pending)

    def _supervise_zone(self, z, zs, c, away, backup, now):
        """Per tick: the setpoint journal, then the session, the owed
        restore, or the orphan check."""
        name = z["name"]
        if not c["available"]:
            c = dict(c, setpoint=None)   # a stale attribute proves nothing
        sp = c["setpoint"]
        if (sp is not None and abs(sp - self.charge_setpoint) > SP_TOL
                and name in self._unowned()):
            self._unowned().discard(name)   # that episode is over
            self._save_unowned()
        if not away:
            # bdl_modes owns the thermostats now: the app writes nothing,
            # and drops any restore and its claim on the zone
            if zs["session"]:
                self._end_session(name, "home mode", restore=False)
            if zs["restore"]:
                zs["restore"] = None
                self._set_problem("restore:" + name, False)
            self._drop_cmd(name)
            return
        self._track_cmd(name, c)
        if zs["session"]:
            self._supervise(z, zs, c, away, backup, now)
        elif zs["restore"]:
            self._verify_restore(z, zs, c, now)
        else:
            self._reset_orphan(z, zs, c, away)

    def _supervise(self, z, zs, c, away, backup, now):
        name = z["name"]
        if not away:
            self._end_session(name, "home mode", restore=False)
            self._drop_cmd(name)
            return
        sess = zs["session"]
        sp = c["setpoint"]
        if sp is not None and abs(sp - self.charge_setpoint) <= SP_TOL:
            sess["confirmed"] = True
        elif sp is not None and (sess.get("confirmed")
                                 or abs(sp - self.away_setpoint) > SP_TOL):
            # a person: anything but charge_setpoint once HA showed it, or
            # anything but the baseline before (a stale read is baseline).
            # Checked before the backup, so it never writes over a person.
            self._invalidate(zs, "override during charge %.1f" % sp)
            self._end_session(name, "manual override", restore=False)
            self._drop_cmd(name)
            return
        if backup:
            self._end_session(name, "backup running", restore=True,
                              done=False)
            return
        # still baseline after the grace: our write never showed
        retry = (sp is not None and not sess.get("confirmed")
                 and self._time() - sess["set_at"] > self.override_grace_s)
        if sess.get("probe"):
            fa = sess.get("front_at")
            if fa and now - fa >= self.probe_after_front_min * 60:
                self._end_session(name, "hot front", restore=True)
            elif now - sess["start"] >= self.probe_max_min * 60:
                self._end_session(name, "max time", restore=True)
            elif retry:
                self._retry_start(z, zs, sp)
            return
        # A capped estimate is available capacity, not a satisfied heat goal.
        if not zs.get("capped") and self._remaining(zs) <= 0:
            self._end_session(name, "budget reached", restore=True)
        elif zs["run_min"] >= z["max_run_min"]:
            self._end_session(name, "max run", restore=True)
        elif now >= (self.live.get("window_end") or 0):
            self._end_session(name, "window end", restore=True)
        elif retry:
            self._retry_start(z, zs, sp)

    def _end_session(self, name, reason, restore=True, done=True):
        z = self.zmap[name]
        zs = self.live["zones"][name]
        sess = zs.get("session")
        if not sess:
            return
        probe = bool(sess.get("probe"))
        zs["session"] = None
        if not probe:
            zs["done"] = done
            zs["stop_reason"] = reason
        if restore and self._apply(z, self.away_setpoint, "%s end: %s" % (
                "probe" if probe else "charge", reason), force=probe):
            zs["restore"] = {"at": self._time(), "tries": 1, "force": probe}
        if probe:
            fa = sess.get("front_at")
            self._event(name, "probe_end",
                        "%s after %.1f min, dip %s, front at %s, heat %.0f" % (
                            reason, (time.time() - sess["start"]) / 60.0,
                            "%.1f" % sess["rmin"] if sess.get("rmin")
                            is not None else "-",
                            "%.1f min" % ((fa - sess["start"]) / 60.0)
                            if fa else "-", zs.get("probe_q", 0.0)))
            return
        self._event(name, "session_end", "%s delivered=%.0f/%.0f run=%.0fmin"
                    % (reason, zs["delivered"], self._target(zs),
                       zs["run_min"]))

    def _retry_start(self, z, zs, sp):
        """The zone still reads away_setpoint override_grace_s after our
        charge_setpoint write: re-send it, and after START_TRIES writes end
        the session (restored) and alert. The caller has checked budget and
        run limits; the time limits are checked here at the current time
        (the tick's `now` can be minutes old)."""
        name = z["name"]
        sess = zs["session"]
        probe = bool(sess.get("probe"))
        t = self._time()
        if probe and t - sess["start"] >= self.probe_max_min * 60:
            self._end_session(name, "max time", restore=True)
            return
        if not probe and t >= (self.live.get("window_end") or 0):
            self._end_session(name, "window end", restore=True)
            return
        tries = sess.get("tries", 1)
        if tries >= START_TRIES:
            msg = ("%s never showed %.1fC after %d writes (still %.1fC); "
                   "%s abandoned." % (z["climate"], self.charge_setpoint,
                                      tries, sp,
                                      "probe" if probe else "charge"))
            self._end_session(name, "setpoint not applied", restore=True)
            self._alert("start:" + name, msg)
            return
        if not self._dispatch_charge(
                z, "%s retry" % ("probe" if probe else "charge start"),
                force=probe, ok=lambda t: (
                    t - sess["start"] < self.probe_max_min * 60 if probe
                    else t < (self.live.get("window_end") or 0))):
            return  # home or past a limit now (next tick ends it)
        sess["set_at"] = self._time()
        sess["tries"] = tries + 1

    def _reset_orphan(self, z, zs, c, away):
        """Safety net: a zone sitting at charge_setpoint with no session or
        restore, where the journal says we owe it a restore (our charge
        write, or a late one landing after our restore, and nobody has
        changed the setpoint since), is left over from a session that
        ended without one. Put it back to away_setpoint. Live zones and
        shadow zones we probed (forced writes). Only while away: at home
        bdl_modes owns the thermostats."""
        name = z["name"]
        sp = c["setpoint"]
        lc = self._cmds().get(name)
        orphan = (away and sp is not None
                  and abs(sp - self.charge_setpoint) <= SP_TOL
                  and lc is not None and lc.get("owe")
                  and not lc.get("foreign")
                  and (self._is_live(name) or lc.get("force")))
        if not orphan:
            zs.pop("orphan_since", None)
            return
        now = self._time()
        since = zs.setdefault("orphan_since", now)
        if now - max(since, lc["at"]) < self.orphan_reset_s:
            return
        zs.pop("orphan_since", None)
        msg = ("%s was left at %.1fC with no charge running (since %s); "
               "reset to %.1fC." % (
                   z["climate"], sp,
                   time.strftime("%H:%M", time.localtime(lc["at"])),
                   self.away_setpoint))
        self._invalidate(zs, "orphaned charge setpoint")
        force = bool(lc.get("force"))
        if not self._apply(z, self.away_setpoint, "orphan reset",
                           force=force):
            return   # no longer away: bdl_modes has it
        zs["restore"] = {"at": self._time(), "tries": 1, "force": force}
        self._event(name, "orphan_reset", msg)
        self._alert("orphan:" + name, msg)

    def _alert(self, key, message, push=True):
        """One-off problem: the _set_problem channels, sent now (no
        confirm hold, no 'recovered'). push=False: log and the persistent
        notification only."""
        nid = "thermal_battery_" + key.replace(":", "_").replace(".", "_")
        self.log("PROBLEM [%s]: %s" % (key, message), level="ERROR")
        try:
            self.call_service("persistent_notification/create",
                              title="Thermal Battery problem",
                              message=message, notification_id=nid)
        except Exception as exc:  # noqa: BLE001
            self.log("notify failed: %s" % exc, level="ERROR")
        if not push:
            return
        for svc in self.notify_services:
            try:
                self.call_service(svc, title="Thermal Battery problem",
                                  message=message)
            except Exception as exc:  # noqa: BLE001
                self.log("notify %s failed: %s" % (svc, exc), level="ERROR")
        self._push("Thermal Battery problem", message)

    def _verify_restore(self, z, zs, c, now):
        """Keep a restore (and its load slot) until it's resolved: the zone
        read away_setpoint CONFIRM_S after our write, or a person took the
        zone. Otherwise (still charge_setpoint, unavailable) re-send every
        minute; alert after 3 tries, warn once after RESTORE_WARN_S. The
        debt itself stays LATE_WRITE_S (orphan reset)."""
        name = z["name"]
        r = zs["restore"]
        if not (r.get("force") or self._is_live(name)):
            zs["restore"] = None
            return
        lc = self._cmds().get(name)
        if (not lc or lc.get("foreign") or not lc.get("owe")
                or (abs(lc["sp"] - self.away_setpoint) <= SP_TOL
                    and lc.get("seen"))):
            zs["restore"] = None
            self._set_problem("restore:" + name, False)
            return
        sp = c["setpoint"]
        t = self._time()
        if t - r.get("since", r["at"]) >= RESTORE_WARN_S and not r.get(
                "warned"):
            r["warned"] = True
            self.log("%s: restore to %.1fC unresolved for %d min (still "
                     "holding its load slot)" % (
                         z["climate"], self.away_setpoint,
                         RESTORE_WARN_S // 60), level="WARNING")
        if sp is not None and abs(sp - self.away_setpoint) <= SP_TOL:
            return  # wait out CONFIRM_S
        if t - r["at"] < 60:
            return
        if r["tries"] >= 3:
            self._set_problem("restore:" + name, True,
                              "Could not restore %s to %.1fC after %d tries "
                              "(still %s)." % (
                                  z["climate"], self.away_setpoint,
                                  r["tries"], "unavailable" if sp is None
                                  else "%.1fC" % sp))
        r.setdefault("since", r["at"])
        if not self._apply(z, self.away_setpoint, "restore retry",
                           force=r.get("force", False)):
            zs["restore"] = None   # no longer away: debt dropped
            self._set_problem("restore:" + name, False)
            return
        r["at"] = t
        r["tries"] += 1

    def _recover_stuck_setpoints(self):
        """After a crash or reload: end leftover sessions (sessions and
        restores from before the journal are adopted into it). A restore
        owed on a zone that reads exactly our charge_setpoint is re-sent;
        at away_setpoint or unavailable nothing is written and a pending
        restore keeps its object and load slot for the tick; any other value was set while we were down: the
        debt is dropped, with an alert, and nothing is written. A live
        zone at charge_setpoint we have no record of isn't provably ours:
        alert only (pushed once per episode)."""
        if not self._is_away():
            return  # bdl_modes owns the thermostats; the tick drops debts
        cmds = self._cmds()
        for z in self.zones:
            name = z["name"]
            zs = self.live["zones"][name]
            if zs.get("session"):
                probe = bool(zs["session"].get("probe"))
                zs["session"] = None
                zs["done"] = False
                self._event(name, "startup_recovery", "")
                cmds.setdefault(name, {"sp": self.charge_setpoint,
                                       "at": self._time(), "owe": True,
                                       "force": probe, "last": None})
            if zs.get("restore"):
                cmds.setdefault(name, {"sp": self.away_setpoint,
                                       "at": zs["restore"]["at"],
                                       "owe": True,
                                       "force": bool(zs["restore"].get(
                                           "force")), "last": None})
            lc = cmds.get(name)
            c = self._climate(z)
            sp = c["setpoint"] if c["available"] else None
            at_charge = (sp is not None
                         and abs(sp - self.charge_setpoint) <= SP_TOL)
            if lc and lc.get("owe") and not lc.get("foreign"):
                if at_charge:
                    zs["restore"] = None
                    if self._apply(z, self.away_setpoint,
                                   "startup recovery", force=True):
                        zs["restore"] = {"at": self._time(), "tries": 1,
                                         "force": True}
                elif sp is not None and abs(
                        sp - self.away_setpoint) > SP_TOL:
                    cmds.pop(name, None)
                    zs["restore"] = None
                    self._alert("changed:" + name,
                                "%s was set to %.1fC while the app was "
                                "down; left alone." % (z["climate"], sp))
                # at away_setpoint or unavailable: nothing is written; the
                # debt keeps a restore (and its load slot) for the tick
                if not zs.get("restore") and name in cmds:
                    zs["restore"] = {"at": lc["at"], "tries": 1,
                                     "force": bool(lc.get("force"))}
                continue
            zs["restore"] = None
            if lc is None and self._is_live(name) and at_charge:
                seen = self._unowned()
                self._alert("orphan:" + name,
                            "%s is at %.1fC with no charge running and no "
                            "record of the app setting it; left alone." % (
                                z["climate"], sp), push=name not in seen)
                if name not in seen:
                    seen.add(name)
                    self._save_unowned()
        self._save_cmds()
        self._save_live()

    def _unowned(self):
        """Zones alerted (pushed) at startup for an unjournaled
        charge_setpoint, until they read something else (kv)."""
        if self._unowned_set is None:
            self._unowned_set = set(self._kv_get("unowned_22") or [])
        return self._unowned_set

    def _save_unowned(self):
        try:
            self._kv_set("unowned_22", sorted(self._unowned()))
        except Exception as exc:  # noqa: BLE001
            self.log("unowned_22 save failed: %s" % exc, level="WARNING")

    def _watchdog(self, kwargs):
        self._check_weather()
        if self._problems:
            self.log("ACTIVE PROBLEMS: %s" % "; ".join(
                self._problems.values()), level="ERROR")

    # ============================================================ problems ==
    def _set_problem(self, key, active, message=""):
        nid = "thermal_battery_" + key.replace(":", "_").replace(".", "_")
        if active:
            if key in self._problems:
                self._problems[key] = message
                return
            now = self._time()
            first = self._pending.setdefault(key, now)
            hold = max(self.problem_confirm_s,
                       self._t_start + self.startup_grace_s - first)
            if now - first < hold:
                return
            self._pending.pop(key, None)
            self._problems[key] = message
            self._alert(key, message)
            self._publish_status()
        elif self._pending.pop(key, None) is not None:
            self.log("transient [%s] cleared before alerting" % key,
                     level="DEBUG")
        elif key in self._problems:
            del self._problems[key]
            self.log("RECOVERED [%s]" % key, level="WARNING")
            self._push("Thermal Battery recovered", "Cleared: %s" % key)
            try:
                self.call_service("persistent_notification/dismiss",
                                  notification_id=nid)
            except Exception:  # noqa: BLE001
                pass
            self._publish_status()

    def _push(self, title, message):
        for r in self.remote_notify:
            svc = str(r["service"]).replace("notify.", "").replace(
                "notify/", "")
            try:
                resp = requests.post(
                    "%s/api/services/notify/%s" % (
                        str(r["url"]).rstrip("/"), svc),
                    headers={"Authorization": "Bearer %s" % r["token"]},
                    json={"title": title, "message": message}, timeout=10)
                resp.raise_for_status()
            except Exception as exc:  # noqa: BLE001
                self.log("remote push %s via %s failed: %s" % (
                    svc, r["url"], exc), level="ERROR")

    def _on_test_notify(self, event, data, kwargs):
        self.log("test notify requested")
        self._push("Thermal Battery test",
                   (data or {}).get("message") or
                   "Test alert from Sun Peaks (appdaemon.bdl).")

    # ================================================================ MQTT ==
    def _mqtt_init(self):
        if mqtt is None or not self.mqtt_host:
            self.log("MQTT unavailable (paho missing or no host)",
                     level="ERROR")
            self.mqtt_enabled = False
            return
        try:
            try:
                client = mqtt.Client(mqtt.CallbackAPIVersion.VERSION1,
                                     client_id="thermal-battery")
            except AttributeError:  # paho < 2.0
                client = mqtt.Client(client_id="thermal-battery")
            if self.mqtt_user:
                client.username_pw_set(self.mqtt_user, self.mqtt_pass)
            client.will_set(self.mqtt_avail, "offline", qos=1, retain=True)
            client.on_connect = self._mqtt_on_connect
            self._mqtt = client
            client.connect_async(self.mqtt_host, self.mqtt_port, keepalive=60)
            client.loop_start()
        except Exception as exc:  # noqa: BLE001
            self.log("MQTT init failed: %s" % exc, level="ERROR")
            self.mqtt_enabled = False

    def _disc(self, client, component, obj, cfg):
        dev = {"identifiers": ["thermal_battery"], "name": "Thermal Battery",
               "manufacturer": "AppDaemon", "model": "learning slab charger"}
        cfg.update({"availability_topic": self.mqtt_avail, "device": dev,
                    "unique_id": "thermal_battery_" + obj})
        client.publish("%s/%s/thermal_battery/%s/config" % (
            self.mqtt_prefix, component, obj), json.dumps(cfg), qos=1,
            retain=True)

    def _mqtt_on_connect(self, client, userdata, flags, rc):
        if rc != 0:
            self.log("MQTT connect failed rc=%s" % rc, level="ERROR")
            return
        b = self.mqtt_base
        self._disc(client, "binary_sensor", "problem", {
            "name": "Problem", "device_class": "problem",
            "state_topic": b + "/problem/state",
            "json_attributes_topic": b + "/problem/attr"})
        self._disc(client, "binary_sensor", "weather_problem", {
            "name": "Weather Problem", "device_class": "problem",
            "state_topic": b + "/weather_problem/state"})
        self._disc(client, "sensor", "status", {
            "name": "Status", "icon": "mdi:home-battery",
            "state_topic": b + "/status/state",
            "json_attributes_topic": b + "/status/attr"})
        for z in self.zones:
            n = z["name"]
            pretty = n.replace("_", " ").title()
            self._disc(client, "sensor", n + "_charge", {
                "name": pretty + " Charge", "icon": "mdi:heating-coil",
                "unit_of_measurement": "C*min", "state_class": "measurement",
                "state_topic": "%s/%s/state" % (b, n),
                "value_template": "{{ value_json.delivered }}",
                "json_attributes_topic": "%s/%s/state" % (b, n)})
            self._disc(client, "sensor", n + "_k", {
                "name": pretty + " k", "icon": "mdi:school",
                "state_class": "measurement",
                "state_topic": "%s/%s/state" % (b, n),
                "value_template": "{{ value_json.k }}"})
        client.publish(self.mqtt_avail, "online", qos=1, retain=True)
        self.log("MQTT connected; discovery published")
        # paho's thread: leave zone state to the tick (it republishes)
        self._mqtt_dirty = True

    def _pub(self, topic, payload):
        if not (self.mqtt_enabled and self._mqtt):
            return
        try:
            if not isinstance(payload, str):
                payload = json.dumps(payload)
            self._mqtt.publish(topic, payload, qos=0, retain=True)
        except Exception as exc:  # noqa: BLE001
            self.log("MQTT publish failed: %s" % exc, level="WARNING")

    def _publish_status(self):
        b = self.mqtt_base
        self._pub(b + "/problem/state", "ON" if self._problems else "OFF")
        self._pub(b + "/problem/attr", {"problems": list(
            self._problems.values())})
        self._pub(b + "/weather_problem/state",
                  "ON" if "weather" in self._problems else "OFF")

    def _publish_all(self):
        if not (self.mqtt_enabled and self._mqtt) or not self.live:
            return
        live = self.live
        b = self.mqtt_base
        charging = [n for n, s in live["zones"].items() if s["session"]]
        if not self._any_live():
            state = "dry_run"
        elif not self._is_away():
            state = "home"
        elif charging:
            state = "charging"
        else:
            state = "idle"
        fmt = (lambda ts: dt.datetime.fromtimestamp(ts, self.tz).isoformat()
               if ts else None)
        # True once home mode has ended every session/probe, every setpoint
        # restore is confirmed and the tank restore has been dispatched:
        # bdl_modes waits for this before writing thermostats (it never
        # touches the tank). The tank debt is cleared only on a settled
        # read-back of target/min/max (tank_restore_settling/_owed).
        quiesced = self._quiesced()
        self._pub(b + "/status/state", state)
        self._pub(b + "/status/attr", {
            "quiesced": quiesced,
            "tank_restore_owed": bool((self._tb or {}).get("owe")),
            "tank_restore_settling": self._tank_settling(),
            "tank_reconcile_pending": bool(self._reconcile_pending),
            "cycle_id": live["cycle_id"], "partial": live.get("partial"),
            "plan_hdh": live.get("plan_hdh"),
            "plan_solar_kwh_m2": live.get("plan_solar"),
            "plan_error": live.get("plan_error"),
            "window_start": fmt(live.get("window_start")),
            "window_end": fmt(live.get("window_end")),
            "window_mean_c": live.get("window_mean_c"),
            "charge_duty": round(live.get("charge_duty", 1.0), 3),
            "window_capacity": live.get("window_capacity", {}),
            "charging": charging, "dry_run": self.dry_run,
            "live_zones": sorted(self.live_zones),
            "weather_last_ok": fmt(self.weather_ok_ts),
        })
        lg = self._kv_get("last_grade") or {}
        lg_zones = lg.get("zones") or {}
        for z in self.zones:
            s = live["zones"][z["name"]]
            self._pub("%s/%s/state" % (b, z["name"]), {
                "delivered": round(s["delivered"], 1),
                "unplanned": round(s["unplanned"], 1),
                "unplanned_min": round(s.get("unplanned_min", 0.0), 1),
                "budget": s["budget"], "target": round(self._target(s), 1),
                "slab_need": s.get("slab_need"),
                "capacity_limited": bool(s.get("capped")),
                "margin_c": s.get("margin"),
                "probe_q": round(s.get("probe_q", 0.0), 1),
                "k": round(self.k[z["name"]], 4),
                "charging": bool(s["session"]), "done": s["done"],
                "run_min": round(s["run_min"], 1),
                "stop_reason": s["stop_reason"], "invalid": s["invalid"],
                "last_grade": lg_zones.get(z["name"]),
                "last_grade_cycle": lg.get("cycle_id"),
            })
        self._publish_status()

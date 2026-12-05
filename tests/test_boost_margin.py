import datetime as dt
import json
import os
import sqlite3
import sys
import tempfile
import threading
import types
import unittest
from unittest.mock import Mock, patch

import tb_slab


with patch.dict(sys.modules, {
    "appdaemon": types.ModuleType("appdaemon"),
    "appdaemon.plugins": types.ModuleType("appdaemon.plugins"),
    "appdaemon.plugins.hass": types.ModuleType("appdaemon.plugins.hass"),
    "appdaemon.plugins.hass.hassapi": types.SimpleNamespace(Hass=object),
    "requests": types.ModuleType("requests"),
}):
    from thermal_battery import WRITE_KINDS, ThermalBattery

TARGET = "number.aeco_1988_hot_tank_target_temperature"
TANK = "sensor.aeco_1988_tank_temperature"
R1 = "binary_sensor.aeco_1988_hp_stage_1_running"
R2 = "binary_sensor.aeco_1988_hp_stage_2_running"
MAC = "binary_sensor.mechanical_room_macon_heat_pump_controller_"
P1, P2 = MAC + "fcec_hp_1_water_pump", MAC + "e540_hp_2_water_pump"
L1, L2 = (MAC + "fcec_hp_1_heat_pump_connected",
          MAC + "e540_hp_2_heat_pump_connected")
LAG = "number.aeco_1988_backup_lag_time"
DIFF = "number.aeco_1988_backup_differential"
AWAY = "input_boolean.away"
BACKUP = "binary_sensor.aeco_1988_backup_running"
T0 = 1_800_000_000.0     # fixed clock origin: no wall-clock in these tests
DELAY = 300              # stage_start_delay_min, production default


def iso(ts):
    return dt.datetime.fromtimestamp(ts, dt.timezone.utc).isoformat()


class FakeHA:
    """HA states on a fake clock, with an HBX-like number/set_value:
    the written value shows at once (optimistic, for `ttl` s), the
    controller takes it `delay` s later (None = never), then the entity
    shows what the controller has. `reject` raises before sending,
    `raise_after` raises after sending.

    The tank target write is two settings (MIN then MAX, as the
    integration does); the entity's state is the controller's computed
    target (`computed` = which setting it follows). Its attributes are
    one poll's snapshot, never optimistic: polled_target and both
    settings as the controller had them when the poll's request started
    (data_acquired_at; polls every `poll` s, frozen at `stall` when the
    feed stalls), published `latency` s later. With `snapshot`, the
    state too shows the controller as of that poll. `partial`: MIN is
    sent, MAX fails (no optimistic display). `no_mm`: an older
    integration without the attributes.

    State changes record last_changed and fire listen_state callbacks
    (queued while `hold`, delivered by flush())."""

    def __init__(self):
        self.now = T0
        self.real = {}       # entity -> controller/HA value
        self.attrs = {}
        self.lc = {}         # entity -> last_changed
        self.listeners = {}
        self.hold = False
        self.queue = []
        self.override = {}   # entity -> (value, until)
        self.pending = []    # (land_at, seq, entity, value[, part])
        self.calls = []
        self.delay = 0.0
        self.ttl = 120.0
        self.reject = False
        self.raise_after = False
        self.fail = set()    # entities whose reads raise
        self.mm = {}         # TARGET settings {"min", "max"}
        self.computed = "max"
        self.partial = False
        self.no_mm = False
        self.snapshot = False
        self.poll = 60
        self.stall = None
        self.latency = 0.0
        self.skew = 0.0      # HA clock - AppDaemon clock (s)
        self.wseq = 0        # integration write counter
        self.wlog = []       # (visible_at, kind, record) - last_target_write
        self.wpub = 0.0      # write records become visible this much later
        self.stamp = True    # False: the integration records no writes
        self.cloud_reject = False   # the cloud rejects the (MIN) request
        self.inflight = False       # outcomes never come back (ok None)
        self.mm_log = []     # (t, seq, part, value): the controller's history
        self._seq = 0
        self.rlc = {}        # forced relay last_changed
        self.bhist = []      # [(t, "on"/"off"/None)]: the polled backup
        self.rhist = {}      # HBX relay -> [(t, value)]: the controller's
        #                      history; HA shows it as of the snapshot
        self.stagger = False  # relay binary sensors lag the target's
        #                       snapshot by one poll (published apart)
        self.no_relays = False  # integration without polled_relays

    def relay_view(self, entity):
        """(value, last_changed) of an HBX relay as HA shows it: from the
        same poll as data_acquired_at; HA saw a change when the first
        poll acquired after it was published."""
        a = self.acquired() - (self.poll if self.stagger else 0)
        val, lc = None, None
        for t, v in self.rhist.get(entity, []):
            if t > a and val is not None:
                break
            if v != val:
                g = (t if t <= T0 - 3600 else
                     T0 + -(-(t - T0) // self.poll) * self.poll)
                val, lc = v, (t if t <= T0 - 3600 else g + self.latency)
        return val, lc

    def relay_at(self, entity, at):
        """The relay as the poll acquired at `at` read it (True/False,
        None = unreadable)."""
        val = None
        for t, v in self.rhist.get(entity, []):
            if t > at:
                break
            val = v
        return {"on": True, "off": False}.get(val)

    def backup_at(self, at):
        """The backup as the poll acquired at `at` read it."""
        val = None
        for t, v in self.bhist:
            if t > at:
                break
            val = v
        return {"on": True, "off": False}.get(val)

    def _changed(self, entity, old, new):
        if old == new:
            return
        self.lc[entity] = self.now
        for cb in self.listeners.get(entity, []):
            if self.hold:
                self.queue.append((cb, entity, old, new))
            else:
                cb(entity, "state", old, new, {})

    def flush(self):
        q, self.queue = self.queue, []
        for cb, e, old, new in q:
            cb(e, "state", old, new, {})

    def listen_state(self, cb, entity, **kw):
        self.listeners.setdefault(entity, []).append(cb)

    def set(self, entity, value, **attrs):
        old = self.real.get(entity)
        self.real[entity] = str(value)
        self.override.pop(entity, None)
        self.attrs[entity] = attrs
        if entity in (R1, R2):
            self.rhist.setdefault(entity, []).append((self.now, str(value)))
        if entity == BACKUP:
            self.bhist.append((self.now, str(value)))
        if entity == TARGET:
            self.mm = {"min": str(value), "max": str(value)}
            self._log("min", value)
            self._log("max", value)
        self._changed(entity, old, str(value))

    def _log(self, part, value, t=None):
        self._seq += 1
        self.mm_log.append((self.now if t is None else t, self._seq, part,
                            None if value is None else str(value)))

    def acquired(self):
        """Request start of the latest published poll."""
        if self.stall is not None:
            return self.stall
        return self.poll_ts(self.now - self.latency)

    def polled(self, at):
        """The controller's MIN/MAX as of time `at`."""
        out = {"min": None, "max": None}
        for t, _, part, v in sorted(self.mm_log):
            if t <= at:
                out[part] = v
        return out

    def set_mm(self, lo, hi):
        self.mm = {"min": None if lo is None else str(lo),
                   "max": None if hi is None else str(hi)}
        self._log("min", lo)
        self._log("max", hi)
        self.real[TARGET] = self.mm[self.computed]
        self.override.pop(TARGET, None)

    def drop(self, entity):
        if entity in (R1, R2):
            self.rhist.setdefault(entity, []).append((self.now, None))
        old = self.real.pop(entity, None)
        self._changed(entity, old, None)

    def poll_ts(self, at=None):
        at = self.now if at is None else at
        if self.stall is not None:
            return self.stall
        return T0 + (at - T0) // self.poll * self.poll

    def _land(self):
        cut = self.poll_ts() if self.snapshot else self.now
        due = sorted(p for p in self.pending if p[0] <= cut)
        for p in due:
            self.pending.remove(p)
            e, v = p[2], str(p[3])
            if e == TARGET:
                for part in ([p[4]] if len(p) > 4 else ["min", "max"]):
                    self.mm[part] = v
                    self._log(part, v, p[0])
                self.real[e] = self.mm[self.computed]
            else:
                self.real[e] = v

    def shown(self, entity):
        self._land()
        o = self.override.get(entity)
        if o and self.now < o[1]:
            return o[0]
        self.override.pop(entity, None)
        return self.real.get(entity)

    def get_state(self, entity, attribute=None):
        if entity in self.fail:
            raise RuntimeError("read failed")
        v = self.shown(entity)
        if v is None:
            return None
        k = self.skew
        lc = self.lc.get(entity, T0 - 86400)
        if entity in self.rhist:
            v, lc = self.relay_view(entity)
            lc = self.rlc.get(entity, lc)
        s = {"state": v, "last_reported": iso(self.now + k),
             "last_changed": iso(lc + k),
             "attributes": dict(self.attrs.get(entity, {}))}
        if entity == TARGET and not self.no_mm:
            a = self.acquired()
            mm = self.polled(a)
            lo, hi = mm["min"], mm["max"]
            pt = mm[self.computed]
            s["attributes"].update(
                polled_target=None if pt is None else float(pt),
                hot_tank_min_temp=None if lo is None else float(lo),
                hot_tank_max_temp=None if hi is None else float(hi),
                data_acquired_at=iso(a + k),
                **self._write_attrs())
            if not self.no_relays:
                s["attributes"]["polled_relays"] = {
                    "stage_1": self.relay_at(R1, a),
                    "stage_2": self.relay_at(R2, a),
                    "backup": self.backup_at(a)}
        if attribute == "all":
            return s
        if attribute:
            return s.get(attribute)
        return v

    def _write_attrs(self):
        """last_target_write / target_write_seq as published now."""
        last, seq = {}, 0
        for vis, kind, rec in self.wlog:
            if vis <= self.now:
                last[kind] = dict(rec, written_at=iso(rec["written_at"]
                                                      + self.skew))
                seq = max(seq, rec["seq"])
        return {"last_target_write": last, "target_write_seq": seq}

    def _wrec(self, kind, value, ok):
        self.wseq += 1
        self.wlog.append((self.now + self.wpub, kind,
                          {"seq": self.wseq, "written_at": self.now,
                           "kind": kind, "value": float(value),
                           "ok": None if self.inflight else ok}))

    def ha_restart(self):
        """HA restarted: the integration's write records start over."""
        self.wlog, self.wseq = [], 0

    def call_service(self, svc, **kw):
        if svc == "number/set_value" and self.reject:
            raise RuntimeError("rejected")
        self.calls.append((self.now, svc, kw))
        if svc == "number/set_value":
            e, v = kw["entity_id"], kw["value"]
            if e == TARGET and self.stamp:
                # the integration records each write before the request
                # and its outcome after: target (the pair), min, max
                if self.cloud_reject:
                    self._wrec("target", v, False)
                    self._wrec("min", v, False)
                elif self.partial:
                    self._wrec("target", v, False)
                    self._wrec("min", v, True)
                else:
                    self._wrec("target", v, not self.raise_after)
                    self._wrec("min", v, True)
                    self._wrec("max", v, not self.raise_after)
            if e == TARGET and self.cloud_reject:
                raise RuntimeError("cloud rejected")
            parts = ["min"] if (self.partial and e == TARGET) else [
                "min", "max"]
            if self.delay is not None:
                for part in parts:
                    self._seq += 1
                    self.pending.append((self.now + self.delay, self._seq,
                                         e, v, part))
                self._land()
            if self.partial and e == TARGET:
                raise RuntimeError("max write failed")
            self.override[e] = (str(v), self.now + self.ttl)
            if self.raise_after:
                raise RuntimeError("timeout after dispatch")

    @property
    def writes(self):
        return [(k["entity_id"], k["value"]) for _, s, k in self.calls
                if s == "number/set_value"]

    def write_times(self, value):
        return [t - T0 for t, s, k in self.calls
                if s == "number/set_value" and k["value"] == value]

    def svc(self, name):
        return [k for _, s, k in self.calls if s == name]


def eco_ha():
    ha = FakeHA()
    ha.now = T0 - 3600      # everything has been in this state a while
    for e, v in ((TARGET, 27.8), (TANK, 30.0), (DIFF, 8.0), (AWAY, "on"),
                 (BACKUP, "off"), (P1, "off"), (P2, "off"), (L1, "on"),
                 (L2, "on"), (R1, "off"), (R2, "off")):
        ha.set(e, v)
    ha.set(LAG, 60, unit_of_measurement="min")
    ha.now = T0
    return ha


def wire(app, ha):
    app._time = lambda: ha.now
    app.get_state = ha.get_state
    app.call_service = ha.call_service
    app.listen_state = ha.listen_state
    app.log = Mock()
    app.run_every = Mock()
    app.run_daily = Mock()
    app.listen_event = Mock()


STAGE_CFG = {"stage_pumps": [P1, P2], "stage_links": [L1, L2],
             "stage_relays": [R1, R2]}


def warm(ha, app):
    """The app has watched two HBX polls before now: the relays' not-both
    run is confirmed, as it would be a couple of polls after a real
    start."""
    t = ha.now
    for d in (-2 * ha.poll, -ha.poll):
        ha.now = t + d
        app._stage(ha.now)
    ha.now = t


def db_app(ha=None, db=None):
    """Bare app with the tank boost configured, production timings."""
    app = ThermalBattery()
    app._db = db or sqlite3.connect(":memory:", check_same_thread=False)
    app._db_lock = threading.Lock()
    app._problems, app._pending = {}, {}
    app._init_kv()
    app._init_db()
    app.boost_enabled = True
    app.boost_entity, app.boost_tank_entity = TARGET, TANK
    app.boost_temp, app.boost_normal, app.boost_ahead = 35.0, 27.8, 6.0
    app.stage_pumps, app.stage_links = [P1, P2], [L1, L2]
    app.stage_relays = [R1, R2]
    app.stage_relay_keys = ["stage_1", "stage_2"]
    app.stage_delay_s, app.stage_off_confirm_s = float(DELAY), 60.0
    app.stage_mismatch_s = 120.0
    app.lag_entity = LAG
    app.restore_margin_s, app.restore_alert_s = 900.0, 600.0
    app.restore_settle_s, app.tick_s = 900.0, 30
    app.hbx_poll_s, app.hbx_ttl_s = 60.0, 120.0
    app.problem_confirm_s, app.startup_grace_s = 120.0, 300.0
    app._t_start = T0 - 3600
    app.notify_services, app.remote_notify = [], []
    app._publish_status = Mock()
    app.away_entity, app.away_state, app.backup_entity = AWAY, "on", BACKUP
    app._mqtt = None
    app._in_window = lambda now: True
    app.live = {"zones": {"z": {"session": {"start": 0}, "capped": True,
                                "restore": None}}}
    if ha is not None:
        wire(app, ha)
    app._tb = app._tb_load()
    if ha is not None:
        app._stage_listen()
    return app


def kv(app, key="tank_boost"):
    return app._kv_get(key)


class Base(unittest.TestCase):
    def setUp(self):
        self.ha = eco_ha()
        self.app = db_app(self.ha)
        warm(self.ha, self.app)

    def tick(self, t):
        self.ha.now = T0 + t
        self.app._tank_boost(self.ha.now)

    def run_to(self, start, end, step=30):
        t = start
        while t <= end:
            self.tick(t)
            t += step

    def target(self):
        return float(self.ha.shown(TARGET))

    def pumps(self, t, on=True, relays=False):
        """Both Arctic pumps (and optionally the HBX relays) at T0 + t."""
        self.ha.now = T0 + t
        v = "on" if on else "off"
        self.ha.set(P1, v)
        self.ha.set(P2, v)
        if relays:
            self.ha.set(R1, v)
            self.ha.set(R2, v)

    def reload(self):
        """A new app instance on the same DB (old listeners gone)."""
        self.ha.listeners.clear()
        self.app = db_app(self.ha, db=self.app._db)
        return self.app


class TankBoostCapTests(Base):
    """Boost only while its restore can be sent restore_margin before the
    ECO-0600's backup lag can run out. Stage-2 start = both Arctic pumps
    on (last not-both observation), less the 5-min call delay."""

    def test_boost_raises_and_persists_intent_first(self):
        seen = []
        orig = self.ha.call_service

        def spy(svc, **kw):
            seen.append(kv(self.app))     # state at the moment of dispatch
            orig(svc, **kw)
        self.app.call_service = spy
        self.tick(0)
        self.assertEqual(self.ha.writes, [(TARGET, 35.0)])  # 30 + 6, capped
        self.assertTrue(seen[0]["owe"])
        self.assertEqual(seen[0]["raise"], [35.0, T0])
        self.assertEqual((seen[0]["entity"], seen[0]["normal"],
                          seen[0]["verify"]), (TARGET, 27.8, "pair"))

    def test_restore_sent_restore_margin_before_lag_expiry(self):
        self.tick(0)
        self.pumps(100)                    # both on at 100
        self.assertEqual(self.app._tb["s2"]["since"], T0 + 100)
        # expiry at 100 - 300 + 3600 = 3400; restore at <= 3400 - 930
        self.tick(2469)
        self.assertEqual(self.ha.writes, [(TARGET, 35.0)])
        self.tick(2470)
        self.assertEqual(self.ha.writes[-1], (TARGET, 27.8))
        self.assertTrue(self.app._tb["restoring"])

    def test_guarantee_with_30s_ticks(self):
        """Ticking every 30 s, the restore goes out >= restore_margin
        before the earliest the lag can expire (the ECO's call up to 5 min
        before both pumps), and 3 sends fit inside the margin."""
        self.tick(0)
        self.ha.delay = None               # ECO never takes the restore
        self.pumps(90)
        self.run_to(90, 3600)
        expiry = 90 - DELAY + 3600
        sends = self.ha.write_times(27.8)
        self.assertLessEqual(sends[0], expiry - 900)
        self.assertGreaterEqual(len([s for s in sends if s < expiry]), 3)

    def test_off_budget_is_lag_less_call_delay(self):
        self.tick(0)
        self.assertEqual(self.app._lag_left(T0, self.app._stage(T0)),
                         3600 - DELAY)

    def test_no_trusted_stage_start_means_no_boost(self):
        ha = eco_ha()
        ha.set(P1, "on")
        ha.set(P2, "on")                   # first sight is both on
        self.ha, self.app = ha, db_app(ha)
        self.run_to(0, 600)
        self.assertEqual(self.ha.writes, [])
        self.assertIsNone(self.app._stage(self.ha.now))
        self.pumps(630, on=False)          # observed off ...
        self.pumps(720)                    # ... long enough: a real start
        self.tick(720)
        self.assertEqual(self.ha.writes, [(TARGET, 35.0)])
        self.assertEqual(self.app._tb["s2"]["since"], T0 + 720)

    def test_blip_keeps_start_and_gaps_only_make_it_earlier(self):
        self.tick(0)
        self.pumps(100)
        self.pumps(1000, on=False)         # 30 s blip: same stage run
        self.pumps(1030)
        self.assertEqual(self.app._tb["s2"]["since"], T0 + 100)
        self.ha.set(P1, "unavailable")     # unit link lost, comes back on
        self.ha.now = T0 + 1100
        self.ha.set(P1, "on")
        self.assertEqual(self.app._tb["s2"]["since"], T0 + 100)
        self.pumps(1200, on=False)         # a real off (>= 60 s)
        self.pumps(1300)
        self.assertEqual(self.app._tb["s2"]["since"], T0 + 1300)

    def test_one_pump_cycling_is_not_stage_2(self):
        self.tick(0)
        self.ha.now = T0 + 100
        self.ha.set(P1, "on")
        self.run_to(100, 2000)
        self.assertEqual(self.app._stage(self.ha.now), ("off", None))
        self.assertEqual(self.ha.writes, [(TARGET, 35.0)])

    def test_restart_with_stage_running_keeps_persisted_start(self):
        self.tick(0)
        self.pumps(600)
        app = self.reload()                # reload, no memory
        self.ha.now = T0 + 700
        self.assertEqual(app._tb["s2"]["since"], T0 + 600)
        self.assertEqual(app._lag_left(T0 + 700, app._stage(T0 + 700)),
                         600 - DELAY + 3600 - 700)

    def test_stage_started_while_app_down_uses_last_not_both_seen(self):
        self.ha.now = T0 + 200
        self.ha.set(P1, "on")              # last not-both seen at 200
        self.ha.listeners.clear()          # app down
        self.ha.now = T0 + 500
        self.ha.set(P2, "on")              # unseen: really started at 500
        self.ha.now = T0 + 3000
        app = self.reload()
        self.assertEqual(app._tb["s2"]["since"], T0 + 200)
        self.tick(3000)                    # 200 - 300 + 3600 - 3000 < 930
        self.assertEqual(self.ha.writes, [])

    def test_late_callback_dated_by_last_changed(self):
        self.tick(0)
        self.ha.hold = True
        self.pumps(100)
        self.ha.now = T0 + 160             # AppDaemon delivers 60 s late
        self.ha.flush()
        self.assertEqual(self.app._tb["s2"]["since"], T0 + 100)

    def test_ha_link_gap_pauses_tracking_and_start_stays_a_lower_bound(
            self):
        self.tick(0)
        self.ha.now = T0 + 100
        self.ha.set(P1, "on")              # last not-both seen at 100
        self.app._on_plugin("plugin_stopped", {}, {})
        self.tick(130)                     # link down: stage unknown
        self.assertEqual(self.ha.writes[-1], (TARGET, 27.8))
        self.ha.listeners.clear()          # no events while down
        self.ha.now = T0 + 900
        self.ha.set(P2, "on")              # started during the gap
        self.ha.now = T0 + 1200
        self.app._on_plugin("plugin_started", {}, {})
        self.assertEqual(self.app._stage(T0 + 1200), ("on", T0 + 100))
        # a fresh instance (AppDaemon re-initializes after the link) too
        app = self.reload()
        self.assertEqual(app._tb["s2"]["since"], T0 + 100)

    def test_lag_read_each_time(self):
        self.tick(0)
        self.pumps(60)
        self.ha.set(LAG, 16, unit_of_measurement="min")
        self.tick(90)                      # 60 - 300 + 960 - 90 = 630 left
        self.assertEqual(self.ha.writes[-1], (TARGET, 27.8))

    def test_untrusted_stage_lag_or_readiness_means_no_boost(self):
        cases = (lambda: self.ha.set(P1, "unavailable"),
                 lambda: self.ha.drop(P2),
                 lambda: self.ha.fail.add(P1),
                 lambda: self.ha.set(L2, "off"),
                 lambda: self.ha.set(L1, "unavailable"),
                 lambda: self.ha.set(R1, "unavailable"),
                 lambda: self.ha.drop(R2),
                 lambda: self.app._on_plugin("plugin_stopped", {}, {}),
                 lambda: setattr(self.app, "stage_pumps", []),
                 lambda: self.ha.set(LAG, "unknown",
                                     unit_of_measurement="min"),
                 lambda: self.ha.set(LAG, 0, unit_of_measurement="min"),
                 lambda: self.ha.set(LAG, -5, unit_of_measurement="min"),
                 lambda: self.ha.set(LAG, "inf", unit_of_measurement="min"),
                 lambda: self.ha.set(LAG, "nan", unit_of_measurement="min"),
                 lambda: self.ha.set(LAG, 3600, unit_of_measurement="s"),
                 lambda: self.ha.set(LAG, 60),               # no unit
                 lambda: self.ha.drop(LAG),
                 lambda: self.ha.fail.add(LAG),
                 lambda: self.ha.fail.add(AWAY),
                 lambda: self.ha.set(BACKUP, "unavailable"),
                 lambda: self.ha.drop(BACKUP),
                 lambda: setattr(self.app, "backup_entity", None),
                 lambda: self.ha.set_mm(None, 27.8),
                 lambda: self.ha.set_mm(27.8, None),
                 lambda: self.ha.set_mm("nan", "nan"),
                 lambda: self.ha.set(TARGET, "unknown"),
                 lambda: setattr(self.app, "lag_entity", None))
        for i, setup in enumerate(cases):
            with self.subTest(case=i):
                self.setUp()
                setup()
                self.tick(0)
                self.assertEqual(self.ha.writes, [])
                self.assertFalse(self.app._tb.get("owe"))
                # mid-boost the same thing restores
                self.setUp()
                self.tick(0)
                setup()
                self.tick(200)             # after the optimistic display
                self.assertEqual(self.ha.writes[-1], (TARGET, 27.8))

    def test_every_end_path_restores(self):
        ends = (lambda: self.ha.set(AWAY, "off"),
                lambda: self.ha.set(BACKUP, "on"),
                lambda: setattr(self.app, "_in_window", lambda n: False),
                lambda: setattr(self.app, "live", None),
                lambda: setattr(self.app, "boost_enabled", False),
                lambda: self.app.live["zones"]["z"].update(session=None))
        for i, end in enumerate(ends):
            with self.subTest(case=i):
                self.setUp()
                self.tick(0)
                end()
                self.run_to(30, 990)
                self.assertEqual(self.ha.writes,
                                 [(TARGET, 35.0), (TARGET, 27.8)])
                self.assertFalse(kv(self.app)["owe"])

    def test_app_never_writes_backup_differential_or_lag(self):
        self.tick(0)
        self.pumps(60, relays=True)
        self.run_to(60, 3600, 60)
        self.ha.set(AWAY, "off")
        self.run_to(3660, 5000, 60)
        self.assertEqual({e for e, _ in self.ha.writes}, {TARGET})


class HbxCrossCheckTests(Base):
    """The HBX relays can only make the start earlier, or stop a boost."""

    def test_relays_earlier_than_pumps_move_the_start_back(self):
        self.run_to(0, 390)                # not-both samples to 360
        self.ha.now = T0 + 400
        self.ha.set(R1, "on")
        self.ha.set(R2, "on")              # cloud saw the call at 400
        self.pumps(450)                    # pumps follow
        # HA saw it with the 420 poll: two polls back
        self.assertEqual(self.app._stage(T0 + 450), ("on", T0 + 420 - 120))

    def test_relays_on_pumps_not_for_too_long_means_no_boost(self):
        self.tick(0)
        self.ha.now = T0 + 100
        self.ha.set(R1, "on")
        self.ha.set(R2, "on")              # pumps stale/absent
        self.run_to(100, 240)              # visible from the 120 poll
        self.assertEqual(self.ha.writes, [(TARGET, 35.0)])
        self.tick(270)                     # > 120 s of disagreement
        self.assertEqual(self.ha.writes[-1], (TARGET, 27.8))

    def test_relay_time_in_future_or_unparseable_means_no_boost(self):
        self.ha.now = T0 + 100
        self.ha.set(R1, "on")
        self.ha.set(R2, "on")
        self.ha.rlc[R2] = T0 + 1000
        self.pumps(150)
        self.tick(150)
        self.assertEqual(self.ha.writes, [])


class StageConfirmTests(Base):
    """A not-both run moves the stage start only once observed
    continuously, with valid data, for stage_off_confirm_s; until then the
    previous (capped) budget stays. HBX only ever moves the start
    earlier."""

    def raises(self):
        return self.ha.write_times(35.0)

    def capped_and_confirmed(self):
        """Boost at 0, stage 2 from 100, capped restore at 2470, debt
        cleared on the snapshot acquired at 3420."""
        self.tick(0)
        self.pumps(100)
        self.run_to(100, 3480)
        self.assertEqual(self.ha.write_times(27.8)[0], 2470)
        self.assertFalse(kv(self.app)["owe"])
        self.assertEqual(self.raises(), [0])

    def test_short_blip_after_capped_restore_gives_no_new_raise(self):
        self.capped_and_confirmed()
        self.pumps(3500, on=False)             # 30 s blip
        self.run_to(3500, 3520, 10)
        self.pumps(3530)
        self.run_to(3530, 3700, 10)
        self.assertEqual(self.raises(), [0])
        self.assertEqual(self.app._tb["s2"]["since"], T0 + 100)
        # a real off (>= 60 s): the stage is over, a fresh budget
        self.pumps(3800, on=False)
        self.run_to(3800, 3850, 10)
        self.assertEqual(self.raises(), [0])   # not confirmed yet
        self.run_to(3860, 3900, 10)
        self.assertEqual(self.raises(), [0, 3860])

    def test_gap_breaks_off_confirmation(self):
        """Off 1000-1090 with P1 unavailable at 1050: the run seen
        without a gap is 1060-1090 (30 s), so the start stays."""
        self.tick(0)
        self.pumps(100)
        self.pumps(1000, on=False)
        self.ha.now = T0 + 1050
        self.ha.set(P1, "unavailable")
        self.ha.now = T0 + 1060
        self.ha.set(P1, "off")
        self.assertEqual(self.app._stage(T0 + 1080), ("on", T0 + 100))
        self.pumps(1090)
        self.assertEqual(self.app._tb["s2"]["since"], T0 + 100)
        # control: the same without the gap confirms
        self.pumps(2000, on=False)
        self.pumps(2090)
        self.assertEqual(self.app._tb["s2"]["since"], T0 + 2090)

    def test_link_down_breaks_off_confirmation(self):
        self.tick(0)
        self.pumps(100)
        self.pumps(1000, on=False)
        self.ha.now = T0 + 1050
        self.app._on_plugin("plugin_stopped", {}, {})
        self.ha.now = T0 + 1060
        self.app._on_plugin("plugin_started", {}, {})
        self.assertEqual(self.app._stage(T0 + 1080), ("on", T0 + 100))
        self.pumps(1090)
        self.assertEqual(self.app._tb["s2"]["since"], T0 + 100)

    def test_unit_link_flap_breaks_off_confirmation(self):
        self.tick(0)
        self.pumps(100)
        self.pumps(1000, on=False)
        self.ha.now = T0 + 1040
        self.ha.set(L2, "off")
        self.ha.now = T0 + 1045
        self.ha.set(L2, "on")
        self.pumps(1090)
        self.assertEqual(self.app._tb["s2"]["since"], T0 + 100)

    def test_relays_cannot_move_an_established_start_later(self):
        """Stage 2 from 100; at 3000 one pump stops and the relays show
        a (re)call at 3000: the start stays 100 through the whole
        disagreement, then no boost."""
        self.tick(0)
        self.pumps(100)
        self.run_to(100, 2990)             # relays watched: not-both
        self.ha.now = T0 + 3000
        self.ha.set(P1, "off")
        self.ha.set(R1, "on")
        self.ha.set(R2, "on")
        for t in range(3000, 3121, 10):
            with self.subTest(t=t):
                self.assertEqual(self.app._stage(T0 + t), ("on", T0 + 100))
        self.assertIsNone(self.app._stage(T0 + 3130))

    def test_relay_newer_than_pump_start_keeps_pump_start(self):
        self.tick(0)
        self.pumps(100)
        self.ha.now = T0 + 400
        self.ha.set(R1, "on")
        self.ha.set(R2, "on")
        self.assertEqual(self.app._stage(T0 + 400), ("on", T0 + 100))

    def test_relays_alone_after_confirmed_off_and_unknown_start(self):
        self.tick(0)                           # pumps off since T0-3600
        self.ha.now = T0 + 120
        self.ha.set(R1, "on")
        self.ha.set(R2, "on")
        self.assertEqual(self.app._stage(T0 + 120), ("on", T0))
        # first sight both on, then one pump off: no start to keep
        ha = eco_ha()
        ha.set(P1, "on")
        ha.set(P2, "on")
        self.ha, self.app = ha, db_app(ha)
        self.ha.now = T0 + 100
        self.ha.set(P1, "off")
        self.ha.set(R1, "on")
        self.ha.set(R2, "on")
        self.assertIsNone(self.app._stage(T0 + 130))

    def test_startup_dates_an_off_run_by_ha_last_changed(self):
        self.ha.now = T0 + 5000
        app = self.reload()
        s2 = app._tb["s2"]
        self.assertFalse(s2["both"])
        self.assertEqual(s2["nb_from"], T0 - 3600)
        # the relays need two HBX samples >= 60 s apart after any start
        self.assertIsNone(app._stage(T0 + 5000))
        self.ha.now = T0 + 5040
        self.assertEqual(app._stage(T0 + 5040), ("off", None))
        self.assertTrue(any("tank boost: stage tracking started" in
                            str(c.args[0])
                            for c in app.log.call_args_list))

    def test_startup_off_run_too_recent_keeps_start(self):
        self.tick(0)
        self.pumps(100)
        self.pumps(1000, on=False)
        self.ha.now = T0 + 1030
        app = self.reload()
        self.assertEqual(app._stage(T0 + 1030), ("on", T0 + 100))
        self.ha.now = T0 + 1061
        # pumps confirmed off, but the relays' off-watch restarted with the
        # app: the cap holds until they've been seen off for 60 s too
        self.assertEqual(app._stage(T0 + 1061), ("on", T0 + 100))
        self.ha.now = T0 + 1091
        self.assertEqual(app._stage(T0 + 1091), ("off", None))


class StageCapTests(Base):
    """The earliest start bound of a stage-2 episode is kept (persisted)
    through disagreements and reloads, and is released only when both the
    pumps and the (current) HBX relays have been seen off for 60 s."""

    def raises(self):
        return self.ha.write_times(35.0)

    def capped(self):
        self.tick(0)
        self.pumps(100)                        # relays not yet showing
        self.run_to(100, 3480)
        self.assertEqual(self.ha.write_times(27.8)[0], 2470)
        self.assertEqual(self.raises(), [0])

    def disagree(self):
        """At 3500 one pump stops while HBX shows both relays on."""
        self.ha.now = T0 + 3500
        self.ha.set(P1, "off")
        self.ha.set(R1, "on")
        self.ha.set(R2, "on")

    def test_disagreement_resolving_keeps_the_cap(self):
        self.capped()
        self.disagree()
        self.run_to(3500, 3580, 10)
        self.ha.now = T0 + 3590
        self.ha.set(P1, "on")                  # no relay drop
        self.run_to(3590, 5000, 10)
        self.assertEqual(self.raises(), [0])
        self.assertEqual(self.app._stage(T0 + 5000), ("on", T0 + 100))
        self.assertEqual(kv(self.app)["s2"]["cap"], T0 + 100)

    def test_reload_mid_disagreement_keeps_the_cap(self):
        self.capped()
        self.disagree()
        self.run_to(3500, 3560, 10)
        self.ha.now = T0 + 3570
        self.app = self.reload()
        self.run_to(3570, 3580, 10)
        self.ha.now = T0 + 3590
        self.ha.set(P1, "on")
        self.run_to(3590, 5000, 10)
        self.assertEqual(self.raises(), [0])
        self.assertEqual(self.app._stage(T0 + 5000), ("on", T0 + 100))

    def test_ha_last_changed_cannot_release_while_relays_on(self):
        """Reload long after a pump went off: HA's last_changed proves a
        long pump-off run, but HBX says stage 2 is still called."""
        self.capped()
        self.disagree()
        self.run_to(3500, 3540, 10)
        self.ha.now = T0 + 5000
        self.app = self.reload()
        self.assertEqual(self.app._stage(T0 + 5000), ("on", T0 + 100))
        self.ha.now = T0 + 5030
        self.ha.set(P1, "on")
        self.run_to(5030, 6000, 10)
        self.assertEqual(self.raises(), [0])

    def test_one_relay_dropping_keeps_the_relay_bound(self):
        """Relays called at 400 (HA 420, start 300), pumps at 450: the earlier
        relay bound stays when one relay drops with the pumps still on."""
        self.run_to(0, 390)
        self.ha.now = T0 + 400
        self.ha.set(R1, "on")
        self.ha.set(R2, "on")
        self.pumps(450)
        self.run_to(450, 1000, 10)
        self.assertEqual(self.app._stage(T0 + 1000), ("on", T0 + 300))
        self.ha.now = T0 + 1000
        self.ha.set(R1, "off")
        self.run_to(1000, 3300, 10)
        self.assertEqual(self.app._stage(T0 + 3300), ("on", T0 + 300))
        # capped restore 2370 s after the relay bound, not the pumps
        self.assertEqual(self.ha.write_times(27.8)[0], 300 + 2370)
        self.assertEqual(self.raises(), [0])

    def test_release_needs_both_sources_off(self):
        self.capped()
        self.disagree()
        self.ha.set(P2, "off")                 # pumps both off at 3500
        self.run_to(3500, 3700, 10)
        self.assertEqual(kv(self.app)["s2"]["cap"], T0 + 100)
        self.assertEqual(self.raises(), [0])
        self.ha.now = T0 + 3700
        self.ha.set(R1, "off")
        self.ha.set(R2, "off")
        # first off snapshot acquired 3720; span 60 s needs the 3780 one
        self.run_to(3700, 3770, 10)
        self.assertEqual(kv(self.app)["s2"]["cap"], T0 + 100)
        self.run_to(3780, 3800, 10)
        self.assertIsNone(kv(self.app)["s2"]["cap"])
        self.assertEqual(self.app._stage(T0 + 3800), ("off", None))

    def test_stale_hbx_is_a_gap_in_the_relay_off_watch(self):
        self.capped()
        self.pumps(3500, on=False)
        self.run_to(3500, 3540, 10)
        self.ha.stall = T0 + 3540              # snapshot stops updating
        self.assertIsNone(self.app._stage(T0 + 3700))
        self.ha.stall = None
        self.run_to(3700, 3710, 10)            # one sample (3660) again
        self.assertEqual(kv(self.app)["s2"]["cap"], T0 + 100)
        self.tick(3720)                        # 3660 + 3720: 60 s span
        self.assertIsNone(kv(self.app)["s2"]["cap"])

    def test_cached_relay_on_is_never_a_fresh_budget(self):
        """App starts with the relays already on and the pumps long off:
        no observed off->on, no cap -> no start."""
        self.ha.set(R1, "on")
        self.ha.set(R2, "on")
        self.ha.now = T0 + 100
        app = self.reload()
        self.assertIsNone(app._stage(T0 + 100))


class RelaySampleTests(Base):
    """The relays' not-both run counts distinct HBX snapshots (different
    data_acquired_at): two or more, all fresh, spanning >= 60 s. App ticks
    re-reading one held snapshot never confirm anything, cap or no cap."""

    def raises(self):
        return self.ha.write_times(35.0)

    def cold(self):
        """A fresh start: no relay samples watched yet."""
        self.ha = eco_ha()
        self.app = db_app(self.ha)

    def test_held_single_snapshot_never_releases_the_cap(self):
        StageCapTests.capped(self)
        self.ha.now = T0 + 3490
        self.ha.set(R1, "on")                  # seen with the 3540 poll
        self.ha.set(R2, "on")
        self.pumps(3500, on=False)
        self.run_to(3500, 3590, 10)
        self.assertEqual(self.app._stage(T0 + 3590), ("on", T0 + 100))
        self.ha.now = T0 + 3550
        self.ha.set(R1, "off")                 # seen with the 3600 poll,
        self.ha.set(R2, "off")                 # which HBX then holds
        self.ha.stall = T0 + 3600
        self.run_to(3600, 3720, 10)            # fresh (ttl 120) throughout
        self.assertEqual(kv(self.app)["s2"]["cap"], T0 + 100)
        self.assertEqual(kv(self.app)["s2"]["r_nb"][2], 1)
        self.pumps(3730)
        self.run_to(3730, 6000, 10)
        self.assertEqual(kv(self.app)["s2"]["cap"], T0 + 100)
        self.assertEqual(self.raises(), [0])

    def test_gate_holds_with_no_cap(self):
        self.cold()
        self.tick(0)                           # one sample (acquired 0)
        self.run_to(30, 59)
        self.assertEqual(self.ha.writes, [])
        self.assertIsNone(kv(self.app)["s2"].get("cap"))
        self.tick(60)                          # 0 + 60: 60 s span
        self.assertEqual(self.ha.writes, [(TARGET, 35.0)])

    def test_held_snapshot_with_no_cap_never_boosts(self):
        self.cold()
        self.ha.stall = T0
        self.run_to(0, 3000)
        self.assertEqual(self.ha.writes, [])

    def test_missed_polls_restart_the_run(self):
        self.cold()
        self.tick(0)                           # acquired 0
        self.tick(200)                         # acquired 180: 180 > 2 polls
        self.assertEqual(self.ha.writes, [])
        self.assertEqual(kv(self.app)["s2"]["r_nb"][2], 1)
        self.tick(240)                         # 180 + 240
        self.assertEqual(self.ha.writes, [(TARGET, 35.0)])

    def test_staggered_publication_never_counts_an_old_off(self):
        """HA publishes the relay binary sensors apart from the target's
        snapshot. At the 3660 poll the new data_acquired_at is out while
        the binary sensors still show the 3600 poll's 'off': read from
        them, that old 'off' would be a second sample spanning 60 s and
        release the cap. The relays come from polled_relays, with that
        snapshot's own time, so the 3660 sample is 'on' and the cap stays."""
        self.ha.stagger = True
        StageCapTests.capped(self)
        self.ha.now = T0 + 3490
        self.ha.set(R1, "on")                  # acquired with 3540
        self.ha.set(R2, "on")
        self.pumps(3500, on=False)
        self.run_to(3500, 3590, 10)
        self.ha.now = T0 + 3550
        self.ha.set(R1, "off")                 # acquired with 3600 only
        self.ha.set(R2, "off")
        self.run_to(3550, 3600, 10)
        self.ha.now = T0 + 3610
        self.ha.set(R1, "on")                  # acquired with 3660
        self.ha.set(R2, "on")
        self.run_to(3610, 3660, 10)
        bs = [self.ha.get_state(e) for e in (R1, R2)]
        self.assertEqual(bs, ["off", "off"])   # binary sensors: one behind
        self.assertEqual(self.ha.get_state(TARGET, attribute="all")[
            "attributes"]["polled_relays"]["stage_1"], True)
        self.assertEqual(kv(self.app)["s2"]["cap"], T0 + 100)
        self.pumps(3670)
        self.run_to(3670, 6000, 10)
        self.assertEqual(kv(self.app)["s2"]["cap"], T0 + 100)
        self.assertEqual(self.raises(), [0])

    def test_relay_start_is_the_last_off_sample(self):
        """An observed off->on: the relays closed after the last sample
        that showed them not both on (acquired 120), not when the 'on'
        sample was taken (180)."""
        self.app.stage_relays = []             # polled_relays only
        self.run_to(0, 170)                    # off samples to 120
        self.ha.now = T0 + 130
        self.ha.set(R1, "on")                  # acquired with 180
        self.ha.set(R2, "on")
        self.ha.now = T0 + 180
        self.assertEqual(self.app._stage(T0 + 180), ("on", T0 + 120))
        self.assertEqual(kv(self.app)["s2"]["r_on"], T0 + 120)

    def test_staggered_backup_publication_blocks_the_raise(self):
        """The poll acquired at 60 saw the backup on; HA hasn't published
        the backup entity yet (still 'off'). polled_relays.backup is True
        -> no raise."""
        self.cold()
        self.run_to(0, 50)                     # relay samples, no raise yet
        self.assertEqual(self.ha.writes, [])
        self.ha.bhist.append((T0 + 55, "on"))  # polled at 60, entity lags
        self.run_to(60, 300)
        self.assertEqual(self.ha.get_state(BACKUP), "off")
        self.assertIs(self.ha.get_state(TARGET, attribute="all")[
            "attributes"]["polled_relays"]["backup"], True)
        self.assertEqual(self.ha.writes, [])

    def test_backup_needs_both_sources_off(self):
        self.cold()
        self.app._stage(T0 - 60)
        self.ha.now = T0 + 60
        self.app._stage(self.ha.now)
        self.assertTrue(self.app._backup_off(self.ha.now))
        cases = {"payload missing": lambda: setattr(self.ha, "no_relays", True),
                 "payload unreadable": lambda: self.ha.bhist.append(
                     (T0, None)),
                 "payload stale": lambda: setattr(self.ha, "stall", T0 - 600),
                 "entity unavailable": lambda: self.ha.set(
                     BACKUP, "unavailable")}
        for name, make in cases.items():
            with self.subTest(name):
                self.ha.no_relays, self.ha.stall = False, None
                self.ha.bhist = [(T0 - 7200, "off")]
                self.ha.real[BACKUP] = "off"
                make()
                self.assertFalse(self.app._backup_off(self.ha.now))

    def test_backup_on_mid_boost_restores(self):
        self.tick(0)
        self.assertEqual(self.ha.writes, [(TARGET, 35.0)])
        self.ha.bhist.append((T0 + 100, "on"))  # polled at 120 only
        self.run_to(30, 150)
        self.assertEqual(self.ha.get_state(BACKUP), "off")
        self.assertEqual(self.ha.writes[-1], (TARGET, 27.8))

    def test_relays_and_their_time_are_one_read(self):
        """The relays and data_acquired_at come from one get_state call
        on the target; the binary sensors are never read for the
        sample."""
        self.cold()
        seen = []
        orig = self.ha.get_state

        def spy(entity, attribute=None):
            seen.append(entity)
            return orig(entity, attribute)
        self.app.get_state = spy
        self.assertEqual(self.app._hbx_relays(T0), (False, T0))
        self.assertEqual(seen, [TARGET])

    def test_missing_or_unreadable_payload_is_a_gap(self):
        self.cold()
        self.ha.no_relays = True               # integration < 2.7.0
        self.assertIsNone(self.app._hbx_relays(T0))
        self.run_to(0, 300)
        self.assertEqual(self.ha.writes, [])
        self.ha.no_relays = False
        self.ha.drop(R2)                       # the poll read no stage 2
        self.ha.now = T0 + 300
        self.assertIsNone(self.app._hbx_relays(self.ha.now + 60))


class AcquisitionTimeTests(Base):
    """The debt clears only on a snapshot acquired after the settle
    deadline: a poll that started before a late raise landed and was
    published after the deadline must not clear it."""

    def test_poll_straddling_the_deadline_does_not_clear(self):
        self.ha.poll, self.ha.latency = 120, 90   # acquired 840, out 930
        self.app.hbx_poll_s, self.app.hbx_ttl_s = 120.0, 240.0
        warm(self.ha, self.app)
        self.ha.delay = None
        self.tick(0)                           # raise in flight
        self.ha.delay = 0
        self.ha.set(AWAY, "off")
        self.tick(30)                          # restore: deadline 930
        self.ha.pending.append((T0 + 890, 0, TARGET, 35.0))
        self.run_to(60, 1020)
        self.assertEqual(self.ha.acquired(), T0 + 840)
        at = self.ha.get_state(TARGET, attribute="all")["attributes"]
        self.assertEqual(at["polled_target"], 27.8)   # as of 840
        self.assertEqual(self.ha.mm, {"min": "35.0", "max": "35.0"})
        self.assertTrue(kv(self.app)["owe"])
        self.tick(1050)                        # 960 snapshot shows 35
        self.assertTrue(kv(self.app)["owe"])
        self.assertEqual(self.ha.write_times(27.8)[-1], 1050)
        cleared = None
        for t in range(1080, 4000, 30):
            self.tick(t)
            if not kv(self.app)["owe"]:
                cleared = t
                break
        self.assertIsNotNone(cleared)
        self.assertGreaterEqual(self.ha.acquired() - T0, 1050 + 900)
        self.assertEqual(self.ha.mm, {"min": "27.8", "max": "27.8"})

    def test_optimistic_state_is_not_a_read_back(self):
        """The state shows the written 35 at once; the snapshot doesn't
        until the controller has it."""
        self.ha.delay = None
        self.tick(0)
        st = self.ha.get_state(TARGET, attribute="all")
        self.assertEqual(st["state"], "35.0")
        self.assertEqual(st["attributes"]["polled_target"], 27.8)
        self.assertEqual(self.app._tank_read(TARGET, T0)["cur"], 27.8)


class RestoreSafetyTests(Base):
    """A restore always sends normal, and only a normal read taken
    restore_settle after the last write of either kind clears the debt."""

    def test_restore_sends_even_when_target_still_reads_normal(self):
        self.ha.delay, self.ha.ttl = 400, 0   # raise not visible yet
        self.tick(0)
        self.assertEqual(self.target(), 27.8)
        self.ha.set(AWAY, "off")
        self.tick(30)
        self.assertEqual(self.ha.writes[-1], (TARGET, 27.8))
        self.assertTrue(kv(self.app)["owe"])

    def test_late_raise_after_restore_is_caught(self):
        """The reviewer's case: raise lands after the restore."""
        self.ha.delay = None
        self.tick(0)                           # raise in flight
        raise_lands = T0 + 400
        self.ha.pending.append((raise_lands, 0, TARGET, 35.0))
        self.ha.delay = 0
        self.ha.set(AWAY, "off")
        cleared_at = None
        for t in range(30, 3000, 30):
            self.tick(t)
            if cleared_at is None and not kv(self.app)["owe"]:
                cleared_at = t
                self.assertFalse(self.ha.pending)
            if t > 2000:
                self.assertEqual(self.target(), 27.8)
            if kv(self.app)["owe"]:
                # handoff waits only for the dispatch; the debt is separate
                self.app.live["zones"]["z"]["session"] = None
                self.assertTrue(self.app._tank_settling())
                self.assertTrue(self.app._quiesced())
        self.assertIsNotNone(cleared_at)
        sends = self.ha.write_times(27.8)
        self.assertEqual(sends[0], 30)
        self.assertTrue(any(400 <= s <= 400 + 330 for s in sends))
        self.assertGreaterEqual(cleared_at, sends[-1] + 900)
        self.assertEqual(self.target(), 27.8)

    def test_reordered_writes_across_restart(self):
        self.ha.delay = 600                    # slow cloud: raise lands late
        self.tick(0)
        self.ha.delay = 0
        self.ha.now = T0 + 60
        self.app._terminate_restore(self.ha.now)   # supervised reload
        self.assertTrue(kv(self.app)["owe"])
        app = db_app(self.ha, db=self.app._db)
        self.app = app
        self.ha.now = T0 + 120
        app._tank_reconcile(self.ha.now)       # start: sends again
        self.assertEqual(self.ha.write_times(27.8), [60, 120])
        self.ha.set(AWAY, "off")
        for t in range(150, 3000, 30):
            self.tick(t)
            if not kv(app)["owe"]:
                break
        self.assertFalse(kv(app)["owe"])
        self.assertGreaterEqual(t, 600 + 900)  # after the raise landed
        self.run_to(t + 30, t + 3600, 300)
        self.assertEqual(self.target(), 27.8)
        self.assertEqual(self.ha.real[TARGET], "27.8")

    def test_mid_boost_home_handoff_quiesces_on_dispatch(self):
        """bdl_modes waits <= 900 s for quiesced; the 15-min settle only
        holds the debt (tank_restore_settling), not the handoff."""
        self.tick(0)
        self.ha.set(AWAY, "off")
        self.app.live["zones"]["z"]["session"] = None
        self.assertFalse(self.app._quiesced())     # raise not undone yet
        self.tick(30)                              # restore dispatched
        self.assertEqual(self.ha.writes[-1], (TARGET, 27.8))
        self.assertTrue(self.app._quiesced())
        self.assertTrue(self.app._tank_settling())
        self.assertTrue(kv(self.app)["owe"])
        self.tick(900)
        self.assertTrue(kv(self.app)["owe"])        # settle not over
        self.tick(930)
        self.assertTrue(kv(self.app)["owe"])        # poll at 900 < 930
        self.tick(960)                              # poll at 960 >= 930
        self.assertFalse(kv(self.app)["owe"])
        self.assertFalse(self.app._tank_settling())
        self.assertTrue(self.app._quiesced())

    def test_handoff_waits_while_restore_cannot_be_dispatched(self):
        self.tick(0)
        self.ha.set(AWAY, "off")
        self.app.live["zones"]["z"]["session"] = None
        self.ha.reject = True                      # service call fails
        self.run_to(30, 600)
        self.assertFalse(self.app._quiesced())
        self.assertFalse(self.app._tank_settling())
        self.ha.reject = False
        self.run_to(630, 660)                      # retry at 330 + 300
        self.assertTrue(self.app._quiesced())

    def test_unresolved_restore_hands_off_but_keeps_debt_and_alerts(self):
        """Dispatched but the ECO never takes it: thermostats can be
        handed over (bdl_modes never touches the tank); the debt stays,
        the restore is re-sent and the alert fires."""
        self.tick(0)
        self.ha.delay, self.ha.ttl = None, 0
        self.ha.set(AWAY, "off")
        self.app.live["zones"]["z"]["session"] = None
        self.run_to(30, 3600)
        self.assertTrue(self.app._quiesced())
        self.assertTrue(kv(self.app)["owe"])
        self.assertGreaterEqual(len(self.ha.write_times(27.8)), 10)
        self.assertEqual(len(self.ha.svc("persistent_notification/create")),
                         1)

    def test_pending_restore_inhibits_reboost(self):
        self.tick(0)
        self.ha.delay = None
        self.ha.set(AWAY, "off")
        self.tick(30)
        self.ha.set(AWAY, "on")                # boost conditions are back
        self.run_to(60, 1800)
        self.assertEqual({v for _, v in self.ha.writes[1:]}, {27.8})
        self.assertTrue(kv(self.app)["owe"])

    def test_restore_independent_of_stage_and_eligibility_reads(self):
        self.tick(0)
        self.ha.fail.update({P1, P2, R1, R2, LAG, AWAY, BACKUP, TANK})
        self.tick(30)
        self.assertEqual(self.ha.writes[-1], (TARGET, 27.8))
        self.run_to(60, 960)
        self.assertFalse(kv(self.app)["owe"])

    def test_restore_tick_runs_when_zone_tick_and_problem_report_crash(self):
        self.tick(0)
        self.ha.set(AWAY, "off")
        self.app._tick_inner = Mock(side_effect=RuntimeError("zone bug"))
        self.app._set_problem = Mock(side_effect=RuntimeError("mqtt down"))
        with self.assertRaises(RuntimeError):
            self.app._tick({})                 # zone tick blows up
        self.ha.now = T0 + 30
        self.app._tank_tick({})                # its own callback
        self.assertEqual(self.ha.writes[-1], (TARGET, 27.8))

    def test_exception_after_dispatch_keeps_debt(self):
        self.ha.raise_after = True
        self.app._tank_tick({})                # boost write raises
        self.assertEqual(self.ha.writes, [(TARGET, 35.0)])
        self.assertTrue(kv(self.app)["owe"])
        self.ha.set(AWAY, "off")
        self.tick(30)                          # restore write raises too
        self.ha.raise_after = False
        # it landed, but its outcome was a failure: not an acknowledgement
        self.run_to(60, 1200)
        self.assertTrue(kv(self.app)["owe"])
        self.assertEqual(self.ha.write_times(27.8), [30, 330])
        self.run_to(1230, 1300)                # 330 + 900: accepted re-send
        self.assertFalse(kv(self.app)["owe"])
        self.assertEqual(self.target(), 27.8)

    def test_raises_limited_to_one_per_retry_interval(self):
        self.ha.delay, self.ha.ttl = None, 0   # never shows: worst case
        for i, t in enumerate(range(0, 900, 30)):
            self.ha.set(TANK, 25.0 + 0.2 * i)  # want changes every tick
            self.tick(t)
        self.assertEqual(self.ha.write_times(self.ha.writes[0][1]), [0])
        self.assertEqual(len(self.ha.writes), 3)   # 0, 300, 600
        self.ha.set(AWAY, "off")
        self.tick(900)                         # restore is never throttled
        self.assertEqual(self.ha.writes[-1], (TARGET, 27.8))

    def test_alert_with_production_timings(self):
        """Alert: not normal 600 s into the restore, + 120 s hold."""
        self.tick(0)
        self.ha.delay, self.ha.ttl = None, 0
        self.ha.set(AWAY, "off")
        self.run_to(30, 720)                   # restore began at 30
        self.assertEqual(self.ha.svc("persistent_notification/create"), [])
        self.tick(750)                         # 30 + 600 + 120
        self.assertEqual(len(self.ha.svc("persistent_notification/create")),
                         1)
        self.run_to(780, 3600)
        self.assertEqual(len(self.ha.svc("persistent_notification/create")),
                         1)
        self.assertTrue(kv(self.app)["alerted"])

    def test_alert_when_normal_but_never_confirmed(self):
        """Reads normal (optimistic) but keeps being re-sent: alert after
        settle + alert + hold."""
        self.tick(0)
        self.ha.stamp = False                  # confirmation can't happen
        self.ha.set(AWAY, "off")
        self.run_to(30, 30 + 900 + 600 + 90)
        self.assertEqual(self.ha.svc("persistent_notification/create"), [])
        self.tick(30 + 900 + 600 + 120)
        self.assertEqual(len(self.ha.svc("persistent_notification/create")),
                         1)

    def test_alert_state_survives_reload_and_clears_on_confirm(self):
        self.tick(0)
        self.ha.delay, self.ha.ttl = None, 0
        self.ha.set(AWAY, "off")
        self.run_to(30, 780)
        app = db_app(self.ha, db=self.app._db)
        self.assertIn("tank_restore", app._problems)
        self.app = app
        self.ha.now = T0 + 800
        app._tank_reconcile(self.ha.now)
        self.run_to(810, 1500)
        self.assertEqual(len(self.ha.svc("persistent_notification/create")),
                         1)
        self.ha.delay = 0
        self.run_to(1530, 3000)
        self.assertEqual(len(self.ha.svc("persistent_notification/dismiss")),
                         1)
        self.assertNotIn("tank_restore", app._problems)
        self.assertFalse(kv(app)["owe"])


class UnownedCheckTests(Base):
    def start(self):
        self.app._tank_reconcile(self.ha.now)

    def test_pending_until_target_readable(self):
        self.ha.drop(TARGET)
        self.start()
        self.assertTrue(self.app._reconcile_pending)
        self.assertFalse(self.app._quiesced())
        self.ha.set(AWAY, "off")
        self.app.live["zones"]["z"]["session"] = None
        self.run_to(30, 300)
        self.assertFalse(self.app._quiesced())
        self.ha.set(TARGET, 33.0)
        self.tick(330)
        self.assertEqual(self.ha.writes, [(TARGET, 27.8)])
        self.assertFalse(self.app._reconcile_pending)
        ev = self.app._db.execute("SELECT detail FROM events WHERE"
                                  " event='tank_unowned_boost'").fetchall()
        self.assertEqual(ev, [("33.0",)])
        self.run_to(360, 1300)
        self.assertTrue(self.app._quiesced())

    def test_pending_blocks_boost_then_normal_read_releases_it(self):
        self.ha.drop(TARGET)
        self.start()
        self.run_to(0, 300)
        self.assertEqual(self.ha.writes, [])
        self.ha.set(TARGET, 27.8)
        self.tick(330)
        self.assertFalse(self.app._reconcile_pending)
        # no HBX snapshot while the entity was gone: the relays' not-both
        # run needs two samples >= 60 s apart (acquired 300 and 360)
        self.assertEqual(self.ha.writes, [])
        self.tick(360)
        self.assertEqual(self.ha.writes, [(TARGET, 35.0)])


class FallingTankTests(Base):
    def test_lower_request_is_sent_at_once(self):
        """Raised, then the tank falls: the lower target goes out on the
        next tick, not after the 5-min raise throttle."""
        self.ha.set(TANK, 28.0)
        self.tick(0)                           # 28 + 6 = 34
        for t, tank in ((60, 27.6), (90, 27.2), (120, 27.2)):
            self.ha.set(TANK, tank)
            self.tick(t)
            self.assertLessEqual(self.target() - tank, 6.0 + 0.05)
        self.assertEqual(self.ha.writes,
                         [(TARGET, 34.0), (TARGET, 33.6), (TARGET, 33.2)])
        self.ha.set(TANK, 28.5)                # rising again: throttled
        self.run_to(150, 360)
        self.assertEqual(self.ha.writes[-1], (TARGET, 33.2))
        self.tick(390)                         # 300 s after the last raise
        self.assertEqual(self.ha.writes[-1], (TARGET, 34.5))

    def test_fast_fall_beyond_max_ahead_restores_at_once(self):
        """The reviewer's case: raised to 35, the tank falls to 25 - a
        10 C gap against the 8 C backup differential: restore, not a
        throttled or stepped correction."""
        self.tick(0)
        self.ha.set(TANK, 25.0)
        self.tick(30)
        self.assertEqual(self.ha.writes, [(TARGET, 35.0), (TARGET, 27.8)])
        self.assertTrue(self.app._tb["restoring"])
        ev = self.app._db.execute("SELECT detail FROM events WHERE"
                                  " event='tank_protect'").fetchall()
        self.assertEqual(len(ev), 1)

    def test_falling_below_normal_plus_tolerance_restores(self):
        self.tick(0)
        self.ha.set(TANK, 20.0)                # want 26 < normal
        self.tick(30)
        self.assertEqual(self.ha.writes[-1], (TARGET, 27.8))
        self.assertTrue(self.app._tb["restoring"])


class HbxFreshnessTests(Base):
    def test_no_boost_without_a_current_poll_or_min_max(self):
        for setup in (lambda: setattr(self.ha, "stall", T0 - 121),
                      lambda: setattr(self.ha, "no_mm", True),
                      lambda: setattr(self.ha, "stall", T0 + 3600)):
            with self.subTest():
                self.setUp()
                setup()
                self.run_to(0, 300)
                self.assertEqual(self.ha.writes, [])


class MinMaxVerifyTests(Base):
    def test_partial_restore_masked_by_computed_target_is_not_confirmed(
            self):
        """MIN goes to normal, MAX stays 35 and the computed target
        follows MIN: reads normal, but the restore must not confirm."""
        self.ha.computed = "min"
        self.tick(0)
        self.ha.partial = True
        self.ha.set(AWAY, "off")
        self.run_to(30, 2400)
        self.assertEqual(self.target(), 27.8)  # looks restored
        self.assertEqual(self.ha.mm["max"], "35.0")
        self.assertTrue(kv(self.app)["owe"])
        self.assertGreaterEqual(len(self.ha.write_times(27.8)), 7)
        self.ha.partial = False
        self.run_to(2430, 3600)
        self.assertEqual(self.ha.mm, {"min": "27.8", "max": "27.8"})
        self.assertFalse(kv(self.app)["owe"])

    def test_stale_poll_does_not_confirm(self):
        self.tick(0)
        self.ha.set(AWAY, "off")
        self.tick(30)
        self.ha.stall = T0 + 60
        self.run_to(60, 1800)
        self.assertTrue(kv(self.app)["owe"])
        self.ha.stall = None                   # re-sent while stale
        last = self.ha.write_times(27.8)[-1]
        self.run_to(1830, 3600)
        self.assertFalse(kv(self.app)["owe"])
        self.assertGreaterEqual(last, 1500)

    def test_older_integration_confirms_on_target_alone(self):
        """No min/max attributes: no boost can run, so a debt left from
        before (or an unowned one) confirms on the target."""
        self.ha.no_mm = True
        self.ha.set(TARGET, 35.0)
        self.app._tank_reconcile(self.ha.now)
        self.assertEqual(self.ha.writes, [(TARGET, 27.8)])
        self.run_to(30, 930)
        self.assertFalse(kv(self.app)["owe"])


class UnownedIntentTests(Base):
    def test_split_max_counts_as_unowned_boost(self):
        self.ha.set_mm(27.8, 35.0)
        self.ha.computed = "min"
        self.ha.set_mm(27.8, 35.0)
        self.app._tank_reconcile(self.ha.now)
        self.assertEqual(self.ha.writes, [(TARGET, 27.8)])
        self.assertTrue(kv(self.app)["owe"])

    def test_event_failure_after_intent_still_restores(self):
        self.ha.set(TARGET, 35.0)
        self.app._event = Mock(side_effect=RuntimeError("db write failed"))
        self.app._tank_reconcile(self.ha.now)
        self.assertTrue(kv(self.app)["owe"])
        self.assertFalse(self.app._reconcile_pending)
        self.assertEqual(self.ha.writes, [(TARGET, 27.8)])

    def test_unsaved_intent_keeps_check_pending_but_still_restores(self):
        self.ha.set(TARGET, 35.0)
        self.app._kv_set = Mock(side_effect=sqlite3.OperationalError(
            "disk I/O error"))
        self.app._tank_reconcile(self.ha.now)
        self.assertTrue(self.app._reconcile_pending)
        self.assertFalse(self.app._quiesced())
        self.assertEqual(self.ha.writes, [(TARGET, 27.8)])
        self.run_to(30, 900)                   # no raise while pending
        self.assertEqual({v for _, v in self.ha.writes}, {27.8})


class SettleSampleTimeTests(Base):
    """The debt clears only on a poll *taken* restore_settle after the
    last write (last_poll), never on a cached earlier sample."""

    def test_cached_normal_poll_then_late_raise_does_not_clear(self):
        """Restore at 30 (deadline 930); the poll at 840 reads normal;
        a delayed raise lands at 890; the check at 930 sees only the
        840 sample."""
        self.ha.snapshot, self.ha.poll = True, 120   # polls 840, 960
        self.ha.delay = None
        self.tick(0)                           # raise in flight
        self.ha.delay = 0
        self.ha.set(AWAY, "off")
        self.tick(30)                          # restore: deadline 930
        self.ha.pending.append((T0 + 890, 0, TARGET, 35.0))
        self.run_to(60, 930)
        self.assertEqual(self.ha.poll_ts(), T0 + 840)
        self.assertEqual(self.target(), 27.8)  # looks restored
        self.assertTrue(kv(self.app)["owe"])
        self.tick(960)                         # 960 poll shows 35: re-send
        self.assertTrue(kv(self.app)["owe"])
        self.assertEqual(self.ha.write_times(27.8), [30, 960])
        cleared = None
        for t in range(990, 3000, 30):
            self.tick(t)
            if not kv(self.app)["owe"]:
                cleared = t
                break
        self.assertIsNotNone(cleared)
        self.assertGreaterEqual(self.ha.poll_ts() - T0, 960 + 900)
        self.assertEqual(self.ha.mm, {"min": "27.8", "max": "27.8"})


class OneClockSettleTests(Base):
    """Settle is judged on the integration's (HA's) clock only: the
    snapshot's data_acquired_at against its own write records'
    written_at.
    A skewed HA clock must not shift the confirmation."""

    def _late_raise(self, skew):
        self.ha.skew = skew
        self.ha.snapshot, self.ha.poll = True, 60    # real cadence
        self.ha.delay = None
        self.tick(0)                           # raise in flight
        self.ha.delay = 0
        self.ha.set(AWAY, "off")
        self.tick(30)                          # restore
        self.ha.pending.append((T0 + 890, 0, TARGET, 35.0))
        cleared = None
        for t in range(60, 4000, 30):
            self.tick(t)
            if not kv(self.app)["owe"]:
                cleared = t
                break
        self.assertIsNotNone(cleared)
        # app clock: the clearing sample was acquired settle after the
        # last (re-)sent write, whatever HA's clock says
        last = self.ha.write_times(27.8)[-1]
        self.assertGreater(last, 890)
        self.assertGreaterEqual(self.ha.poll_ts() - T0, last + 900)
        self.assertEqual(self.ha.mm, {"min": "27.8", "max": "27.8"})
        self.assertEqual(self.target(), 27.8)

    def test_ha_clock_ahead_does_not_clear_early(self):
        self._late_raise(+60)

    def test_ha_clock_ahead_30s_also_waits(self):
        self._late_raise(+30)

    def test_ha_clock_behind_still_clears(self):
        self._late_raise(-60)

    def test_unstamped_write_never_clears_and_is_resent(self):
        self.ha.snapshot = True
        self.tick(0)
        self.ha.stamp = False
        self.ha.set(AWAY, "off")
        self.run_to(30, 3000)
        self.assertTrue(kv(self.app)["owe"])
        self.assertFalse(kv(self.app)["quiesced"]) \
            if "quiesced" in kv(self.app) else None
        self.assertGreaterEqual(len(self.ha.write_times(27.8)), 3)
        self.ha.stamp = True                   # stamping works again
        cleared = None
        for t in range(3030, 6000, 30):
            self.tick(t)
            if not kv(self.app)["owe"]:
                cleared = t
                break
        self.assertIsNotNone(cleared)

    def test_ha_restart_resets_counter_then_resend_confirms(self):
        self.ha.snapshot = True
        self.tick(0)
        self.ha.set(AWAY, "off")
        self.tick(30)                          # restore stamped seq 2
        self.ha.ha_restart()                   # HA restarted
        self.run_to(60, 300)
        self.assertTrue(kv(self.app)["owe"])
        cleared = None
        for t in range(330, 3000, 30):
            self.tick(t)
            if not kv(self.app)["owe"]:
                cleared = t
                break
        self.assertIsNotNone(cleared)
        self.assertEqual(self.ha.write_times(27.8)[:2], [30, 330])
        self.assertGreaterEqual(self.ha.poll_ts() - T0, 330 + 900)

    def test_stale_stamp_from_before_our_write_does_not_confirm(self):
        """The stamp/counter didn't move for our restore (e.g. the write
        never reached the integration): an old stamp can't settle it."""
        self.ha.snapshot = True
        self.tick(0)                           # raise stamped seq 1
        self.ha.stamp = False
        self.ha.set(AWAY, "off")
        self.tick(30)                          # restore not stamped
        self.run_to(60, 1200)
        self.assertTrue(kv(self.app)["owe"])


class WriteAckTests(Base):
    """A restore is acknowledged only by an accepted write of normal on
    each of target, MIN and MAX, numbered past the counter noted before
    it - never by an older write's stamp."""

    def owe(self):
        return kv(self.app)["owe"]

    def test_delayed_raise_seq_then_rejected_restore_never_clears(self):
        """The raise (lands late, at 2000) is recorded but its records only
        become visible after the app noted the counter for its restore; the
        restore is rejected by the cloud. The raise's stamp (seq past the
        noted value) must not acknowledge it."""
        self.ha.snapshot = True
        self.ha.wpub = 400                     # records visible 400 s late
        self.ha.delay = 2000                   # the raise lands at 2000
        self.tick(0)                           # raise: records seq 1-3
        self.ha.delay = 0
        self.ha.cloud_reject = True
        self.ha.set(AWAY, "off")
        self.tick(30)                          # noted seq 0; rejected
        self.assertEqual(kv(self.app)["wseq"], 0)
        self.run_to(60, 1900)
        self.assertTrue(self.owe())            # never acknowledged
        self.assertGreaterEqual(len(self.ha.write_times(27.8)), 6)
        self.ha.cloud_reject = False           # the cloud accepts again
        cleared = None
        for t in range(1930, 6000, 30):
            self.tick(t)
            if not self.owe():
                cleared = t
                break
        self.assertIsNotNone(cleared)
        self.assertEqual(self.ha.mm, {"min": "27.8", "max": "27.8"})
        self.assertEqual(self.target(), 27.8)
        self.assertGreater(cleared, 2000 + 900)   # after the raise landed

    def test_failed_max_leaves_debt_and_retries(self):
        self.ha.snapshot = True
        self.tick(0)
        self.ha.partial = True                 # MIN accepted, MAX fails
        self.ha.set(AWAY, "off")
        self.run_to(30, 1500)
        self.assertTrue(self.owe())
        self.assertGreaterEqual(len(self.ha.write_times(27.8)), 4)

    def test_in_flight_outcome_never_acknowledges(self):
        self.ha.snapshot = True
        self.tick(0)
        self.ha.inflight = True
        self.ha.set(AWAY, "off")
        self.run_to(30, 2000)
        self.assertTrue(self.owe())

    def test_someone_elses_value_on_a_field_does_not_acknowledge(self):
        """Our restore accepted, then another writer sets MAX to 30: the
        MAX record is past our counter but not normal."""
        self.ha.snapshot = True
        self.tick(0)
        self.ha.set(AWAY, "off")
        self.tick(30)
        self.ha.wseq += 1
        self.ha.wlog.append((self.ha.now, "max", {
            "seq": self.ha.wseq, "written_at": self.ha.now, "kind": "max",
            "value": 30.0, "ok": True}))
        self.run_to(60, 300)
        self.assertTrue(self.owe())

    def test_foreign_value_with_a_normal_read_back_is_not_an_ack(self):
        """Another writer's accepted 30 on every field, past our counter,
        while the controller still reads normal: not our restore, so it's
        re-sent, and only that write can acknowledge."""
        self.ha.snapshot = True
        self.tick(0)
        self.ha.set(AWAY, "off")
        self.tick(30)
        for kind in WRITE_KINDS:
            self.ha.wseq += 1
            self.ha.wlog.append((self.ha.now, kind, {
                "seq": self.ha.wseq, "written_at": self.ha.now,
                "kind": kind, "value": 30.0, "ok": True}))
        cleared = None
        for t in range(60, 3000, 30):
            self.tick(t)
            if not self.owe():
                cleared = t
                break
        self.assertEqual(self.ha.write_times(27.8)[:2], [30, 330])
        self.assertIsNotNone(cleared)
        self.assertGreaterEqual(cleared, 330 + 900)

    def test_records_from_before_our_counter_are_not_an_ack(self):
        """An older accepted normal on every field (before the counter the
        app noted), and our own writes never recorded: no ack, ever."""
        for kind in WRITE_KINDS:
            self.ha.wseq += 1
            self.ha.wlog.append((T0 - 7200, kind, {
                "seq": self.ha.wseq, "written_at": T0 - 7200,
                "kind": kind, "value": 27.8, "ok": True}))
        self.ha.stamp = False
        self.ha.snapshot = True
        self.tick(0)
        self.ha.set(AWAY, "off")
        self.run_to(30, 3000)
        self.assertTrue(self.owe())
        self.assertEqual(self.ha.mm, {"min": "27.8", "max": "27.8"})

    def test_malformed_records_are_not_an_ack(self):
        self.ha.snapshot = True
        self.tick(0)
        self.ha.set(AWAY, "off")
        self.tick(30)
        for vis, kind, rec in self.ha.wlog:
            rec["ok"] = "yes"                  # not a bool
        self.run_to(60, 1200)
        self.assertTrue(self.owe())            # re-sent, not acknowledged
        self.assertEqual(self.ha.write_times(27.8), [30, 330])


class ProtectiveRestoreTests(Base):
    """Judged on what the ECO reports: a late raise, a split pair or an
    unsafe gap restores at once, whatever the raise throttle says."""

    def events(self):
        return [d for (d,) in self.app._db.execute(
            "SELECT detail FROM events WHERE event='tank_protect'")]

    def test_late_raise_after_a_lowering_restores(self):
        """35 is slow (lands at 600); the tank falls a little and 34.5
        goes out at 60 and lands. Then the old 35 lands."""
        self.ha.delay = 600
        self.ha.set(TANK, 30.0)
        self.tick(0)
        self.ha.delay = 0
        self.ha.set(TANK, 28.5)
        self.tick(60)
        self.assertEqual(self.ha.writes, [(TARGET, 35.0), (TARGET, 34.5)])
        self.run_to(90, 570)
        self.assertEqual(len(self.ha.writes), 2)
        self.tick(600)                         # 35 lands: above 34.5
        self.assertEqual(self.ha.writes[-1], (TARGET, 27.8))
        self.assertTrue(self.app._tb["restoring"])
        self.assertIn("late raise", self.events()[0])

    def test_split_pair_restores_after_optimistic_display(self):
        self.tick(0)
        self.ha.set_mm(35.0, 27.8)             # MAX didn't take
        self.tick(60)                          # poll 60: still optimistic
        self.assertEqual(self.ha.writes, [(TARGET, 35.0)])
        self.tick(150)                         # poll 120 = write + ttl
        self.assertEqual(self.ha.writes[-1], (TARGET, 27.8))
        self.assertIn("split", self.events()[0])

    def test_gap_bypasses_raise_throttle(self):
        self.ha.delay, self.ha.ttl = None, 0
        self.tick(0)                           # asked 35, shows 27.8
        self.ha.set(TARGET, 35.0)              # ... then the ECO has it
        self.ha.set(TANK, 28.0)                # falling fast
        self.tick(30)
        self.assertEqual(self.ha.writes[-1], (TARGET, 27.8))
        self.assertIn("above tank", self.events()[0])


class ReadinessTests(Base):
    def test_stale_normal_at_start_then_fresh_35_is_restored(self):
        self.ha.stall = T0 - 600               # stale snapshot: 27.8
        self.app._tank_reconcile(self.ha.now)
        self.assertTrue(self.app._reconcile_pending)
        self.app._in_window = lambda now: False
        self.run_to(30, 300)
        self.assertTrue(self.app._reconcile_pending)
        self.assertFalse(self.app._quiesced())
        self.ha.stall = None
        self.ha.set(TARGET, 35.0)              # first current poll: 35
        self.tick(330)
        self.assertEqual(self.ha.writes, [(TARGET, 27.8)])
        self.assertEqual(kv(self.app)["verify"], "pair")

    def test_incomplete_snapshot_keeps_reconcile_pending(self):
        self.ha.set_mm(None, 27.8)
        self.app._tank_reconcile(self.ha.now)
        self.run_to(30, 300)
        self.assertTrue(self.app._reconcile_pending)
        self.assertEqual(self.ha.writes, [])
        self.ha.set_mm(27.8, 27.8)
        self.tick(330)
        self.assertFalse(self.app._reconcile_pending)


class DebtVerifyTests(Base):
    """A debt incurred with pair verification needs pair verification;
    only legacy debts confirm on the target alone."""

    def test_pair_debt_survives_integration_rollback(self):
        self.tick(0)
        self.ha.no_mm = True                   # rolled back to 2.6
        self.ha.computed = "min"
        self.ha.set_mm(27.8, 35.0)             # target hides MAX 35
        self.ha.set(AWAY, "off")
        self.run_to(30, 3600)
        self.assertTrue(kv(self.app)["owe"])
        self.assertGreaterEqual(len(self.ha.write_times(27.8)), 10)
        self.assertIn("handoff", self.app._problems["tank_restore"])
        self.ha.no_mm = False                  # 2.7 back: verifiable
        self.run_to(3630, 5000)
        self.assertFalse(kv(self.app)["owe"])

    def test_debt_without_verify_field_is_pair(self):
        self.app._kv_set("tank_boost", {"owe": True, "entity": TARGET,
                                        "normal": 27.8,
                                        "raise": [35.0, T0 - 60]})
        app = self.reload()
        self.ha.no_mm = True
        app._tank_reconcile(self.ha.now)
        self.run_to(30, 2000)
        self.assertTrue(kv(app)["owe"])

    def test_legacy_debt_confirms_on_target_alone(self):
        self.app._db.execute("DELETE FROM kv WHERE key='tank_boost'")
        self.app._kv_set("live", {"boost_active": True})  # pre-kv debt
        app = self.reload()
        self.assertEqual(app._tb["verify"], "legacy")
        self.ha.no_mm = True
        app._tank_reconcile(self.ha.now)
        self.run_to(30, 930)
        self.assertFalse(kv(app)["owe"])


class InitializeRecoveryTests(unittest.TestCase):
    """Real initialize() against an existing DB."""

    def setUp(self):
        fd, self.path = tempfile.mkstemp(suffix=".db")
        os.close(fd)
        self.ha = eco_ha()
        self.order = []

    def tearDown(self):
        for p in (self.path, self.path + "-wal", self.path + "-shm"):
            if os.path.exists(p):
                os.remove(p)

    def seed(self, key, value):
        c = sqlite3.connect(self.path)
        c.execute("CREATE TABLE IF NOT EXISTS kv (key TEXT PRIMARY KEY,"
                  " value TEXT)")
        c.execute("INSERT OR REPLACE INTO kv VALUES (?,?)",
                  (key, json.dumps(value)))
        c.commit()
        c.close()

    def start(self, enabled=True, target=TARGET, migrate=None,
              weather=None):
        app = ThermalBattery()
        wire(app, self.ha)
        orig = self.ha.call_service

        def call(svc, **kw):
            if svc == "number/set_value":
                self.order.append(("write", kw["entity_id"], kw["value"]))
            orig(svc, **kw)
        app.call_service = call
        app.run_every = Mock(side_effect=lambda cb, *a: self.order.append(
            ("every", getattr(cb, "__name__", "?"))))
        app.args = {
            "db_path": self.path, "away_entity": AWAY,
            "backup_entity": BACKUP,
            "radiant_supply_entity": "sensor.supply",
            "predict": {"enabled": False, "slab": False},
            "mqtt_enabled": False,
            "zones": [{"name": "z", "climate": "climate.z",
                       "return_entity": "sensor.z_return"}],
            "tank_boost": {"enabled": enabled, "target_entity": target,
                           "tank_entity": TANK, "lag_entity": LAG,
                           **STAGE_CFG},
        }
        app._refresh_weather = Mock(side_effect=weather or (
            lambda k: self.order.append("weather")))
        app._startup_cycle = Mock(
            side_effect=lambda: self.order.append("plan"))
        app._recover_stuck_setpoints = Mock(
            side_effect=lambda: self.order.append("setpoints"))
        if migrate is not None:
            app._migrate_margin = migrate
        app.initialize()
        app.live = {"zones": {}}
        app._in_window = lambda now: False
        return app

    def owed(self, value=35.0, entity=TARGET, shown=None):
        self.ha.set(entity, value if shown is None else shown)
        self.seed("tank_boost", {"owe": True, "entity": entity,
                                 "normal": 27.8,
                                 "raise": [value, T0 - 60]})

    def test_persisted_debt_restored_first_and_tank_tick_registered(self):
        self.owed()
        self.ha.set(AWAY, "off")
        app = self.start(
            migrate=Mock(side_effect=lambda: self.order.append("migrate")))
        self.assertEqual(self.order[:4],
                         [("write", TARGET, 27.8), ("every", "_tank_tick"),
                          "migrate", "weather"])
        self.assertTrue(app._tank_settling())    # dispatched, not settled
        self.assertTrue(app._quiesced())
        self.ha.now = T0 + 900
        app._tank_tick({})
        self.assertFalse(app._kv_get("tank_boost")["owe"])
        self.assertTrue(app._quiesced())

    def test_debt_resent_even_if_target_reads_normal(self):
        self.owed(shown=27.8)          # raise may still land
        self.start()
        self.assertEqual(self.ha.writes, [(TARGET, 27.8)])

    def test_startup_planning_failure_still_schedules_everything(self):
        self.owed()

        def boom(k):
            raise RuntimeError("open-meteo down")
        self.start(weather=boom)
        names = [o[1] for o in self.order if o[0] == "every"]
        self.assertEqual(names[0], "_tank_tick")
        self.assertIn("_tick", names)
        self.assertIn("setpoints", self.order)

    def test_reload_with_boost_disabled_and_changed_entity(self):
        other = "number.other_tank_target"
        self.owed(entity=TARGET)
        app = self.start(enabled=False, target=other)
        self.assertEqual(self.ha.writes, [(TARGET, 27.8)])
        self.ha.now = T0 + 900
        app._tank_tick({})
        self.assertFalse(app._kv_get("tank_boost")["owe"])

    def test_unowned_boost_restored_and_reported(self):
        self.ha.set(TARGET, 33.0)
        app = self.start()
        self.assertEqual(self.ha.writes, [(TARGET, 27.8)])
        ev = app._db.execute("SELECT detail FROM events WHERE"
                             " event='tank_unowned_boost'").fetchall()
        self.assertEqual(ev, [("33.0",)])

    def test_unreadable_target_at_start_keeps_check_pending(self):
        self.ha.drop(TARGET)
        app = self.start()
        self.assertTrue(app._reconcile_pending)
        self.assertFalse(app._quiesced())

    def test_normal_target_and_no_debt_writes_nothing(self):
        app = self.start()
        self.assertEqual(self.ha.writes, [])
        self.assertFalse(app._reconcile_pending)

    def test_legacy_live_boost_flag_is_honoured(self):
        self.ha.set(TARGET, 35.0)
        self.seed("live", {"boost_active": True, "zones": {}})
        app = self.start(enabled=True)
        self.assertEqual(self.ha.writes, [(TARGET, 27.8)])
        self.assertTrue(app._kv_get("tank_boost")["owe"])

    def test_terminate_with_rejected_restore_keeps_debt(self):
        self.owed()
        self.ha.delay = None
        app = self.start()
        self.ha.reject = True
        app.terminate()                      # must not raise
        self.assertTrue(app._kv_get("tank_boost")["owe"])
        app._db.close()
        self.ha.reject, self.ha.delay = False, 0
        self.order.clear()
        self.start()
        self.assertEqual(self.order[0], ("write", TARGET, 27.8))

    def test_terminate_dispatches_but_keeps_debt(self):
        self.owed()
        app = self.start()
        n = len(self.ha.writes)
        app.terminate()
        self.assertEqual(self.ha.writes[n:], [(TARGET, 27.8)])
        self.assertTrue(app._kv_get("tank_boost")["owe"])

    def test_migration_failure_does_not_block_start_or_recovery(self):
        self.owed()
        app = self.start(migrate=Mock(side_effect=sqlite3.OperationalError(
            "database is locked")))
        self.assertEqual(self.ha.writes[0], (TARGET, 27.8))
        self.assertIn("weather", self.order)
        self.assertFalse(app._has_excluded)
        self.assertEqual(app._margin("z", T0), (0.5, 0))

    def test_old_schema_db_is_migrated_on_start(self):
        c = sqlite3.connect(self.path)
        c.execute("CREATE TABLE decisions (cycle_id TEXT, zone TEXT,"
                  " issued_ts INTEGER, target REAL, slab_t REAL, k_left REAL,"
                  " slab_need REAL, capped INTEGER, low_none REAL,"
                  " low_with REAL, rate REAL, state TEXT, params TEXT,"
                  " added REAL, hind_low REAL, actual_low REAL,"
                  " PRIMARY KEY(cycle_id, zone))")
        issued = int(dt.datetime(2026, 12, 2, 12).timestamp())
        c.execute("INSERT INTO decisions (cycle_id, zone, issued_ts,"
                  " hind_low, actual_low) VALUES ('2026-12-02', 'z', ?, 13,"
                  " 12.5)", (issued,))
        c.execute("INSERT INTO decisions (cycle_id, zone, issued_ts)"
                  " VALUES ('2026-12-03', 'z', ?)", (issued + 86400,))
        c.commit()
        c.close()
        app = self.start()
        self.assertTrue(app._has_excluded)
        rows = dict(app._db.execute(
            "SELECT cycle_id, excluded FROM decisions").fetchall())
        # no grade row / no away history: unknown, stays NULL
        self.assertEqual(rows, {"2026-12-02": None, "2026-12-03": None})


class MarginExclusionTests(unittest.TestCase):
    TZ = dt.timezone(dt.timedelta(hours=-7))

    def setUp(self):
        self.app = app = db_app()
        app.margin_days, app.margin_quantile = 7, 0.9
        app.margin_min_n, app.margin_default, app.margin_max = 5, 0.5, 1.0
        app.margin_settle_h = 48
        app.sample_s, app.min_sample_coverage = 600, 0.5
        app.tz = self.TZ
        app.grade_time = dt.time(9, 0)
        app.night_start = dt.time(22, 0)
        app.log = Mock()
        app._migrate_margin()          # adds decisions.excluded
        self.now = 100 * 86400

    def decision(self, cid, zone, issued, err, excluded=None):
        self.app._db.execute(
            "INSERT INTO decisions (cycle_id, zone, issued_ts, hind_low,"
            " actual_low, excluded) VALUES (?,?,?,?,?,?)",
            (cid, zone, issued, 12.5 + err, 12.5, excluded))

    def away(self, zone, start, end, away=1, step=600):
        self.app._db.executemany(
            "INSERT INTO samples (ts, zone, away) VALUES (?,?,?)",
            [(t, zone, away) for t in range(int(start), int(end), step)])

    def grade(self, cid, zone, reason):
        self.app._db.execute("INSERT INTO cycles (cycle_id, zone, reason)"
                             " VALUES (?,?,?)", (cid, zone, reason))

    def test_reason_classifier(self):
        self.assertEqual(tb_slab.margin_exclusion(
            ["home mode", "coasting (no heat added, low 19.3)"]), "home mode")
        self.assertEqual(tb_slab.margin_exclusion(
            ["slab-controlled: k held", "capacity-limited"]), "")
        for r in ("manual setpoint 22.0", "override during charge 18.0",
                  "partial cycle", "night samples 30%"):
            self.assertEqual(tb_slab.margin_exclusion([r, "overshoot"]), r)

    def test_only_explicitly_valid_nights_count(self):
        for i in range(5):
            self.decision("c%d" % i, "ski", self.now - (i + 1) * 86400, 0.1,
                          "")
        self.decision("n1", "ski", self.now - 86400 + 60, 2.0, None)
        self.decision("h1", "ski", self.now - 2 * 86400 + 60, 2.1,
                      "home mode")
        m, n = self.app._margin("ski", self.now)
        self.assertEqual(n, 5)
        self.assertAlmostEqual(m, 0.1)

    def test_four_to_five_valid_nights_boundary(self):
        for i in range(4):
            self.decision("c%d" % i, "ski", self.now - (i + 1) * 86400, 0.8,
                          "")
        self.decision("n", "ski", self.now - 5 * 86400, 0.8, None)
        self.assertEqual(self.app._margin("ski", self.now), (0.5, 4))
        self.app._db.execute("UPDATE decisions SET excluded='' WHERE"
                             " cycle_id='n'")
        m, n = self.app._margin("ski", self.now)
        self.assertEqual(n, 5)
        self.assertAlmostEqual(m, 0.8)

    def test_old_schema_counts_nothing(self):
        self.decision("c", "ski", self.now - 86400, 0.9, "")
        self.app._has_excluded = False
        self.assertEqual(self.app._margin("ski", self.now), (0.5, 0))

    def test_missing_evidence_is_unknown_not_clean(self):
        app = self.app
        ce = self.now + 86400
        issued = self.now + 5 * 3600
        t0 = issued - 48 * 3600
        # no grade row
        self.away("ski", t0, ce)
        self.assertIsNone(app._margin_exclusion("c", "ski", issued, ce))
        # graded, but no samples at all
        self.grade("d", "main", "slab-controlled: k held")
        self.assertIsNone(app._margin_exclusion("d", "main", issued, ce))
        # graded, away samples cover < 50% of the span
        self.away("main", ce - 0.4 * (ce - t0), ce)
        self.assertIsNone(app._margin_exclusion("d", "main", issued, ce))
        # graded and observed away for the span
        self.grade("d", "ski", "slab-controlled: k held")
        self.assertEqual(app._margin_exclusion("d", "ski", issued, ce), "")

    def test_home_mode_from_settle_window_through_grade_end(self):
        app = self.app
        ce = self.now + 86400
        issued = self.now + 5 * 3600
        self.grade("c", "ski", "home mode; coasting (no heat added, low"
                   " 19.3)")
        self.assertEqual(app._margin_exclusion("c", "ski", issued, ce),
                         "home mode")
        self.grade("d", "ski", "slab-controlled: k held")
        self.away("ski", issued - 48 * 3600, ce)
        self.assertEqual(app._margin_exclusion("d", "ski", issued, ce), "")
        app._db.execute("INSERT INTO samples (ts, zone, away) VALUES"
                        " (?, 'ski', 0)", (issued - 60 * 3600,))  # too early
        self.assertEqual(app._margin_exclusion("d", "ski", issued, ce), "")
        app._db.execute("INSERT INTO samples (ts, zone, away) VALUES"
                        " (?, 'ski', 0)", (ce - 600,))   # home after issue
        self.assertEqual(app._margin_exclusion("d", "ski", issued, ce),
                         "home mode within 48h")

    def test_grade_to_score_path(self):
        """_score_decisions (as run at grade) classifies each decision from
        its cycles row and samples; only the valid one reaches _margin."""
        app = self.app
        cs = dt.datetime(2026, 12, 2, 9, 0, tzinfo=self.TZ)
        ce = cs + dt.timedelta(days=1)
        issued = int(cs.timestamp()) + 6 * 3600
        t0 = issued - 48 * 3600
        zones = {"valid": "slab-controlled: k held", "home": "ok",
                 "nograde": None, "nohist": "ok", "partial": "partial cycle"}
        for z, reason in zones.items():
            app._db.execute(
                "INSERT INTO decisions (cycle_id, zone, issued_ts, state,"
                " params) VALUES ('2026-12-02', ?, ?, '{}', '{}')",
                (z, issued))
            if reason is not None:
                self.grade("2026-12-02", z, reason)
            if z != "nohist":
                self.away(z, t0, ce.timestamp())
        app._db.execute("INSERT INTO samples (ts, zone, away) VALUES"
                        " (?, 'home', 0)", (issued + 3600,))
        steps = [{"t": t, "Tout": -5.0, "T": 12.5, "q": 0.0}
                 for t in range(issued, int(ce.timestamp()), 900)]
        app._slab_steps = lambda zone, a, b: steps
        with patch.object(tb_slab, "simulate",
                   side_effect=lambda p, x, s: [(13.0, None) for _ in s]):
            app._score_decisions("2026-12-02", cs, ce)
        got = dict(app._db.execute(
            "SELECT zone, excluded FROM decisions").fetchall())
        self.assertEqual(got, {"valid": "", "home": "home mode within 48h",
                               "nograde": None, "nohist": None,
                               "partial": "partial cycle"})
        for z in zones:
            n = app._margin(z, issued + 86400)[1]
            self.assertEqual(n, 1 if z == "valid" else 0, z)

    def test_migration_resumes_and_leaves_unknown_null(self):
        app = self.app
        issued = int(dt.datetime(2026, 11, 29, 12,
                                 tzinfo=self.TZ).timestamp())
        self.decision("2026-11-29", "ski", issued, 2.1)
        self.decision("2026-12-02", "ski", issued + 3 * 86400, 0.2)
        self.decision("2026-12-03", "ski", issued + 4 * 86400, 0.2)
        self.grade("2026-11-29", "ski", "home mode")
        self.grade("2026-12-02", "ski", "ok")
        self.away("ski", issued + 86400, issued + 5 * 86400)
        app._migrate_margin()
        rows = dict(app._db.execute(
            "SELECT cycle_id, excluded FROM decisions").fetchall())
        self.assertEqual(rows, {"2026-11-29": "home mode", "2026-12-02": "",
                                "2026-12-03": None})   # no grade row
        # its grade shows up later: the next start classifies it
        self.grade("2026-12-03", "ski", "ok")
        app._migrate_margin()
        self.assertEqual(app._db.execute(
            "SELECT excluded FROM decisions WHERE cycle_id='2026-12-03'"
        ).fetchone()[0], "")

    def test_migration_adds_missing_column(self):
        app = self.app
        app._db.execute("DROP TABLE decisions")
        app._db.execute("CREATE TABLE decisions (cycle_id TEXT, zone TEXT,"
                        " issued_ts INTEGER, hind_low REAL, actual_low REAL)")
        app._has_excluded = False
        app._migrate_margin()
        cols = {r[1] for r in app._db.execute("PRAGMA table_info(decisions)")}
        self.assertIn("excluded", cols)
        self.assertTrue(app._has_excluded)


if __name__ == "__main__":
    unittest.main()

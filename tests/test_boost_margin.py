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
    from thermal_battery import ThermalBattery

TARGET = "number.aeco_1988_hot_tank_target_temperature"
TANK = "sensor.aeco_1988_tank_temperature"
STAGE2 = "binary_sensor.aeco_1988_hp_stage_2_running"
LAG = "number.aeco_1988_backup_lag_time"
DIFF = "number.aeco_1988_backup_differential"
AWAY = "input_boolean.away"
BACKUP = "binary_sensor.aeco_1988_backup_running"
T0 = 1_800_000_000.0     # fixed clock origin: no wall-clock in these tests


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
    target (`computed` = which setting it follows) and its attributes
    carry both settings plus the integration's last successful poll
    (every `poll` s, frozen at `stall` when the feed stalls). `partial`:
    MIN is sent, MAX fails (no optimistic display). `no_mm`: an older
    integration without the attributes."""

    def __init__(self):
        self.now = T0
        self.real = {}       # entity -> controller/HA value
        self.attrs = {}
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
        self.poll = 60
        self.stall = None
        self._seq = 0

    def set(self, entity, value, **attrs):
        self.real[entity] = str(value)
        self.override.pop(entity, None)
        self.attrs[entity] = attrs
        if entity == TARGET:
            self.mm = {"min": str(value), "max": str(value)}

    def set_mm(self, lo, hi):
        self.mm = {"min": str(lo), "max": str(hi)}
        self.real[TARGET] = self.mm[self.computed]
        self.override.pop(TARGET, None)

    def drop(self, entity):
        self.real.pop(entity, None)

    def poll_ts(self):
        if self.stall is not None:
            return self.stall
        return T0 + (self.now - T0) // self.poll * self.poll

    def _land(self):
        due = sorted(p for p in self.pending if p[0] <= self.now)
        for p in due:
            self.pending.remove(p)
            e, v = p[2], str(p[3])
            if e == TARGET:
                for part in ([p[4]] if len(p) > 4 else ["min", "max"]):
                    self.mm[part] = v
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
        s = {"state": v, "last_reported": iso(self.now),
             "attributes": dict(self.attrs.get(entity, {}))}
        if entity == TARGET:
            o = self.override.get(TARGET)
            lo, hi = ((o[0], o[0]) if o and self.now < o[1]
                      else (self.mm.get("min"), self.mm.get("max")))
            if not self.no_mm:
                s["attributes"].update(
                    hot_tank_min_temp=None if lo is None else float(lo),
                    hot_tank_max_temp=None if hi is None else float(hi),
                    last_poll=iso(self.poll_ts()))
        if attribute == "all":
            return s
        if attribute:
            return s.get(attribute)
        return v

    def call_service(self, svc, **kw):
        if svc == "number/set_value" and self.reject:
            raise RuntimeError("rejected")
        self.calls.append((self.now, svc, kw))
        if svc == "number/set_value":
            e, v = kw["entity_id"], kw["value"]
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
    for e, v in ((TARGET, 27.8), (TANK, 30.0), (STAGE2, "off"),
                 (DIFF, 8.0), (AWAY, "on"), (BACKUP, "off")):
        ha.set(e, v)
    ha.set(LAG, 60, unit_of_measurement="min")
    return ha


def wire(app, ha):
    app._time = lambda: ha.now
    app.get_state = ha.get_state
    app.call_service = ha.call_service
    app.log = Mock()
    app.run_every = Mock()
    app.run_daily = Mock()
    app.listen_event = Mock()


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
    app.stage2_entity, app.lag_entity = STAGE2, LAG
    app.restore_margin_s, app.restore_alert_s = 900.0, 600.0
    app.restore_settle_s, app.tick_s = 900.0, 30
    app.hbx_poll_s = 60.0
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
    return app


def kv(app, key="tank_boost"):
    return app._kv_get(key)


class Base(unittest.TestCase):
    def setUp(self):
        self.ha = eco_ha()
        self.app = db_app(self.ha)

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


class TankBoostCapTests(Base):
    """Boost only while its restore can be sent restore_margin before the
    ECO-0600's backup lag can run out."""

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
        self.assertEqual((seen[0]["entity"], seen[0]["normal"]),
                         (TARGET, 27.8))

    def test_restore_sent_restore_margin_before_lag_expiry(self):
        self.tick(0)                       # stage seen off at 0
        self.ha.set(STAGE2, "on")
        self.tick(30)                      # on since the last off: 0
        self.assertEqual(self.app._tb["s2"]["on"], T0)
        # budget: lag - one HBX poll (the stage may have come on just
        # after the poll that saw it off)
        self.tick(3600 - 60 - 931)         # 931 s left: boost holds
        self.assertEqual(self.ha.writes, [(TARGET, 35.0)])
        self.tick(3600 - 60 - 930)         # margin + one tick left
        self.assertEqual(self.ha.writes[-1], (TARGET, 27.8))
        self.assertTrue(self.app._tb["restoring"])

    def test_guarantee_with_30s_ticks(self):
        """Ticking every 30 s, the restore goes out >= restore_margin
        before the lag can expire, and 3 sends fit inside the margin."""
        self.tick(0)
        self.ha.delay = None               # ECO never takes the restore
        self.ha.set(STAGE2, "on")
        self.run_to(30, 3600)
        sends = self.ha.write_times(27.8)
        self.assertLessEqual(sends[0], 3600 - 900)
        self.assertGreaterEqual(len([s for s in sends if s < 3600]), 3)

    def test_no_trusted_stage_start_means_no_boost(self):
        self.ha.set(STAGE2, "on")          # first sight is on: start unknown
        self.run_to(0, 600)
        self.assertEqual(self.ha.writes, [])

    def test_budget_resets_only_on_observed_off(self):
        self.tick(0)
        self.ha.set(STAGE2, "on")
        self.run_to(30, 2670)              # restore at 2670
        self.run_to(2700, 3570)            # confirmed 900 s after it
        self.assertFalse(kv(self.app)["owe"])
        n = len(self.ha.writes)
        # unavailable then on again (HA restart, new last_changed): no reset
        self.ha.set(STAGE2, "unavailable")
        self.tick(3600)
        self.ha.set(STAGE2, "on")
        self.run_to(3630, 3900)
        self.assertEqual(len(self.ha.writes), n)
        self.ha.set(STAGE2, "off")         # observed off: a full lag again
        self.tick(3930)
        self.assertEqual(self.ha.writes[-1], (TARGET, 35.0))

    def test_restart_uses_last_persisted_off_as_lower_bound(self):
        self.run_to(0, 600, 300)           # off seen, persisted every 5 min
        self.assertEqual(kv(self.app)["s2"]["off_seen"], T0 + 600)
        app = db_app(self.ha, db=self.app._db)    # reload, no memory
        self.app = app
        self.ha.set(STAGE2, "on")
        self.tick(700)
        self.assertEqual(app._tb["s2"]["on"], T0 + 600)
        self.assertEqual(app._lag_left(T0 + 700, "on"), 3600 - 60 - 100)
        self.assertEqual(self.ha.writes, [(TARGET, 35.0)])
        self.assertFalse(app._tb.get("restoring"))

    def test_restart_with_old_off_record_gives_no_fresh_budget(self):
        self.tick(0)                       # off at 0, then 1 h of no ticks
        app = db_app(self.ha, db=self.app._db)
        self.app = app
        self.ha.set(STAGE2, "on")
        self.tick(3000)                    # on since <= 0: 600 s left
        self.assertEqual(self.ha.writes, [(TARGET, 35.0), (TARGET, 27.8)])

    def test_lag_read_each_time(self):
        self.tick(0)
        self.ha.set(STAGE2, "on")
        self.tick(60)
        self.ha.set(LAG, 16, unit_of_measurement="min")
        self.tick(90)                      # 960 - 90 = 870 left
        self.assertEqual(self.ha.writes[-1], (TARGET, 27.8))

    def test_untrusted_stage_or_lag_means_no_boost(self):
        cases = (lambda: self.ha.set(STAGE2, "unavailable"),
                 lambda: self.ha.drop(STAGE2),
                 lambda: self.ha.fail.add(STAGE2),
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
                 lambda: setattr(self.app, "stage2_entity", None),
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
                self.tick(30)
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
                self.run_to(30, 960)
                self.assertEqual(self.ha.writes,
                                 [(TARGET, 35.0), (TARGET, 27.8)])
                self.assertFalse(kv(self.app)["owe"])

    def test_app_never_writes_backup_differential_or_lag(self):
        self.tick(0)
        self.ha.set(STAGE2, "on")
        self.run_to(30, 3600, 60)
        self.ha.set(AWAY, "off")
        self.run_to(3660, 5000, 60)
        self.assertEqual({e for e, _ in self.ha.writes}, {TARGET})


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
        self.ha.fail.update({STAGE2, LAG, AWAY, BACKUP, TANK})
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
        self.run_to(60, 1000)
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
        self.app._tb["raise"] = [35.0, T0 + 10 ** 6]   # confirmation can't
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
        self.assertEqual(self.ha.writes, [(TARGET, 35.0)])


class FallingTankTests(Base):
    def test_lower_request_is_sent_at_once(self):
        """Raised to 35, then the tank falls: the lower target goes out
        on the next tick, not after the 5-min raise throttle."""
        self.tick(0)                           # tank 30 -> 35
        for t, tank in ((60, 25.0), (90, 24.0), (120, 24.0)):
            self.ha.set(TANK, tank)
            self.tick(t)
            self.assertLessEqual(self.target() - tank, 6.0 + 0.05)
        self.assertEqual(self.ha.writes,
                         [(TARGET, 35.0), (TARGET, 31.0), (TARGET, 30.0)])
        self.ha.set(TANK, 26.0)                # rising again: throttled
        self.run_to(150, 360)
        self.assertEqual(self.ha.writes[-1], (TARGET, 30.0))
        self.tick(390)                         # 300 s after the last raise
        self.assertEqual(self.ha.writes[-1], (TARGET, 32.0))

    def test_falling_below_normal_plus_tolerance_restores(self):
        self.tick(0)
        self.ha.set(TANK, 20.0)                # want 26 < normal
        self.tick(30)
        self.assertEqual(self.ha.writes[-1], (TARGET, 27.8))
        self.assertTrue(self.app._tb["restoring"])


class HbxFreshnessTests(Base):
    def test_stalled_feed_does_not_advance_stage_off(self):
        """HA keeps showing 'off' from a stalled feed for 30 min; the
        stage really came on early. When the feed returns showing 'on',
        the run is timed from the last off seen on a current poll."""
        self.tick(0)                           # off on poll T0
        self.ha.stall = T0                     # feed stops after T0
        self.run_to(30, 1800)
        self.assertEqual(self.app._tb["s2"]["off_seen"], T0)
        # stale feed: boost ends at the first stale tick (> 2 polls old),
        # the restore can't be verified so it is re-sent, nothing raised
        self.assertEqual(self.ha.writes[0], (TARGET, 35.0))
        self.assertEqual({v for _, v in self.ha.writes[1:]}, {27.8})
        self.assertEqual(self.ha.write_times(27.8)[0], 150)
        self.assertTrue(kv(self.app)["owe"])
        self.ha.stall = None
        self.ha.set(STAGE2, "on")
        self.tick(1830)
        self.assertEqual(self.app._tb["s2"]["on"], T0)
        self.assertEqual(self.app._lag_left(T0 + 1830, "on"),
                         3600 - 60 - 1830)

    def test_missed_ticks_keep_the_last_fresh_off(self):
        self.tick(0)
        self.ha.set(STAGE2, "on")              # no ticks for 45 min
        self.tick(2700)                        # 3540 - 2700 = 840 left
        self.assertEqual(self.app._tb["s2"]["on"], T0)
        self.assertEqual(self.ha.writes[-1], (TARGET, 27.8))

    def test_off_is_dated_by_the_poll_not_the_tick(self):
        self.tick(119)                         # poll at 60
        self.assertEqual(self.app._tb["s2"]["off_seen"], T0 + 60)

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
                           "tank_entity": TANK, "stage2_entity": STAGE2,
                           "lag_entity": LAG},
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

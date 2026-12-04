import datetime as dt
import json
import os
import sqlite3
import sys
import tempfile
import threading
import time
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


def iso(ts):
    return dt.datetime.fromtimestamp(ts, dt.timezone.utc).isoformat()


class FakeHA:
    """Entity states plus a number/set_value that the ECO-0600 may apply,
    ignore (apply=False) or reject (raise)."""

    def __init__(self):
        self.st = {}
        self.calls = []
        self.apply = True
        self.reject = False
        self.raise_after = False

    def set(self, entity, value, changed=None):
        now = time.time()
        old = self.st.get(entity)
        if changed is None:
            changed = (old["_lc"] if old and old["state"] == str(value)
                       else now)
        self.st[entity] = {"state": str(value), "_lc": changed,
                           "last_changed": iso(changed),
                           "last_reported": iso(now)}

    def get_state(self, entity, attribute=None):
        s = self.st.get(entity)
        if s is None:
            return None
        if attribute == "all":
            return dict(s)
        if attribute:
            return s.get(attribute)
        return s["state"]

    def call_service(self, svc, **kw):
        if svc == "number/set_value" and self.reject:
            raise RuntimeError("rejected")
        self.calls.append((svc, kw))
        if svc == "number/set_value" and self.apply:
            self.set(kw["entity_id"], kw["value"])
        if svc == "number/set_value" and self.raise_after:
            raise RuntimeError("timeout after dispatch")

    @property
    def writes(self):
        return [(k["entity_id"], k["value"]) for s, k in self.calls
                if s == "number/set_value"]

    def svc(self, name):
        return [k for s, k in self.calls if s == name]


def eco_ha():
    ha = FakeHA()
    for e, v in ((TARGET, 27.8), (TANK, 30.0), (STAGE2, "off"), (LAG, 60),
                 (DIFF, 8.0), (AWAY, "on"), (BACKUP, "off")):
        ha.set(e, v)
    return ha


def wire(app, ha):
    app.get_state = ha.get_state
    app.call_service = ha.call_service
    app.log = Mock()
    app.run_every = Mock()
    app.run_daily = Mock()
    app.listen_event = Mock()


def db_app(ha=None):
    """Bare app on an in-memory DB with the tank boost configured."""
    app = ThermalBattery()
    app._db = sqlite3.connect(":memory:", check_same_thread=False)
    app._db_lock = threading.Lock()
    app._problems, app._pending = {}, {}
    app._init_kv()
    app._init_db()
    app.boost_enabled = True
    app.boost_entity, app.boost_tank_entity = TARGET, TANK
    app.boost_temp, app.boost_normal, app.boost_ahead = 35.0, 27.8, 6.0
    app.stage2_entity, app.lag_entity = STAGE2, LAG
    app.restore_margin_s, app.restore_alert_s = 900.0, 600.0
    app.problem_confirm_s, app.startup_grace_s, app._t_start = 0, 0, 0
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


class TankBoostCapTests(unittest.TestCase):
    """Boost only while it can be over (normal target read back) before the
    ECO-0600's backup lag can run out after the 2nd stage comes on."""

    def setUp(self):
        self.ha = eco_ha()
        self.app = db_app(self.ha)
        self.t0 = time.time()

    def tick(self, dt_s):
        self.app._tank_boost(self.t0 + dt_s)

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
        self.assertEqual(seen[0]["entity"], TARGET)
        self.assertEqual(seen[0]["normal"], 27.8)

    def test_cap_ends_boost_before_lag_and_no_reboost_while_stage_on(self):
        self.tick(0)
        on = self.t0 + 900
        self.ha.set(STAGE2, "on", changed=on)
        self.tick(900 + 44 * 60)               # 44 min of stage 2: still ok
        self.assertEqual(self.ha.writes, [(TARGET, 35.0)])
        self.tick(900 + 45 * 60)               # lag 60 - margin 15
        self.assertEqual(self.ha.writes[-1], (TARGET, 27.8))
        self.assertTrue(self.app._tb["restoring"])
        self.tick(900 + 46 * 60)               # read back: debt cleared
        self.assertFalse(kv(self.app)["owe"])
        self.tick(900 + 50 * 60)               # stage still on: inside margin
        self.assertEqual(len(self.ha.writes), 2)
        self.ha.set(STAGE2, "off")
        self.tick(900 + 52 * 60)               # stage off: a full lag ahead
        self.assertEqual(self.ha.writes[-1], (TARGET, 35.0))

    def test_no_start_inside_margin(self):
        self.ha.set(STAGE2, "on", changed=self.t0 - 46 * 60)
        self.tick(0)
        self.assertEqual(self.ha.writes, [])

    def test_lag_read_each_time(self):
        self.tick(0)
        self.ha.set(STAGE2, "on", changed=self.t0 + 60)
        self.tick(120)
        self.assertEqual(len(self.ha.writes), 1)
        self.ha.set(LAG, 16)       # someone shortened the lag: 1 min budget
        self.tick(180)
        self.assertEqual(self.ha.writes[-1], (TARGET, 27.8))

    def test_unknown_stage_or_lag_means_no_boost(self):
        for setup in (lambda: self.ha.set(STAGE2, "unavailable"),
                      lambda: self.ha.set(LAG, "unknown"),
                      lambda: self.ha.set(LAG, 0),
                      lambda: self.ha.st.pop(STAGE2),
                      lambda: self.ha.st.pop(LAG),
                      lambda: setattr(self.app, "stage2_entity", None),
                      lambda: setattr(self.app, "lag_entity", None)):
            self.setUp()
            setup()
            self.tick(0)
            self.assertEqual(self.ha.writes, [])
            self.assertFalse(self.app._tb.get("owe"))

    def test_unknown_stage_mid_boost_restores(self):
        self.tick(0)
        self.ha.set(STAGE2, "unavailable")
        self.tick(60)
        self.assertEqual(self.ha.writes[-1], (TARGET, 27.8))

    def test_ha_restart_does_not_move_stage2_start_forward(self):
        self.tick(0)
        self.ha.set(STAGE2, "on", changed=self.t0 + 60)
        self.tick(120)
        self.ha.set(STAGE2, "on", changed=self.t0 + 40 * 60)  # HA restarted
        self.tick(41 * 60)
        self.tick(46 * 60)    # 45 min since the real start
        self.assertEqual(self.ha.writes[-1], (TARGET, 27.8))

    def test_every_end_path_restores(self):
        for end in (lambda: self.ha.set(AWAY, "off"),
                    lambda: self.ha.set(BACKUP, "on"),
                    lambda: setattr(self.app, "_in_window", lambda n: False),
                    lambda: setattr(self.app, "live", None),
                    lambda: setattr(self.app, "boost_enabled", False),
                    lambda: self.app.live["zones"]["z"].update(session=None)):
            self.setUp()
            self.tick(0)
            end()
            self.tick(60)
            self.tick(120)
            self.assertEqual(self.ha.writes, [(TARGET, 35.0), (TARGET, 27.8)])
            self.assertFalse(kv(self.app)["owe"])

    def test_pending_restore_inhibits_reboost(self):
        self.tick(0)
        self.ha.apply = False
        self.ha.set(AWAY, "off")
        self.tick(60)
        self.ha.set(AWAY, "on")          # boost conditions are back
        for m in range(2, 12):
            self.tick(m * 60)
        self.assertEqual({v for _, v in self.ha.writes[1:]}, {27.8})
        self.assertTrue(kv(self.app)["owe"])

    def test_quiesced_until_restore_read_back_even_with_boost_disabled(self):
        self.tick(0)
        self.ha.apply = False
        self.ha.set(AWAY, "off")
        self.app.live["zones"]["z"]["session"] = None
        self.app.boost_enabled = False
        self.tick(60)
        self.assertFalse(self.app._quiesced())
        self.ha.set(TARGET, 27.8)
        self.tick(120)
        self.assertTrue(self.app._quiesced())

    def test_unconfirmed_restore_retries_and_alerts_once(self):
        self.tick(0)
        self.ha.apply = False
        self.ha.set(AWAY, "off")
        for m in range(1, 13):
            self.tick(m * 60)
        restores = [w for w in self.ha.writes if w[1] == 27.8]
        self.assertEqual(len(restores), 3)        # at 1, 6 and 11 min
        self.assertEqual(len(self.ha.svc("persistent_notification/create")),
                         1)                         # at 11 min (10 + 1)
        self.assertTrue(kv(self.app)["alerted"])

    def test_alert_state_survives_reload(self):
        self.tick(0)
        self.ha.apply = False
        self.ha.set(AWAY, "off")
        for m in range(1, 13):
            self.tick(m * 60)
        db = self.app._db
        app = db_app(self.ha)
        app._db = db
        app._tb = app._tb_load()
        self.assertIn("tank_restore", app._problems)
        self.app = app
        self.tick(13 * 60)
        self.assertEqual(len(self.ha.svc("persistent_notification/create")),
                         1)
        self.ha.set(TARGET, 27.8)
        self.tick(14 * 60)
        self.assertEqual(len(self.ha.svc("persistent_notification/dismiss")),
                         1)
        self.assertNotIn("tank_restore", app._problems)
        self.assertFalse(kv(app)["owe"])

    def test_restore_runs_when_zone_tick_crashes(self):
        self.tick(0)
        self.ha.set(AWAY, "off")
        self.app._tick_inner = Mock(side_effect=RuntimeError("zone bug"))
        self.app._tick({})
        self.assertEqual(self.ha.writes[-1], (TARGET, 27.8))

    def test_exception_after_dispatch_keeps_debt(self):
        self.ha.raise_after = True
        self.app._tick_inner = Mock()
        self.app._set_problem = Mock()
        self.app._tick({})                 # boost write raises after landing
        self.assertEqual(self.ha.writes, [(TARGET, 35.0)])
        self.assertTrue(kv(self.app)["owe"])
        self.ha.raise_after = False
        self.ha.set(AWAY, "off")
        self.app._tick({})
        self.app._tick({})
        self.assertEqual(self.ha.st[TARGET]["state"], "27.8")
        self.assertFalse(kv(self.app)["owe"])

    def test_app_never_writes_backup_differential_or_lag(self):
        self.tick(0)
        self.ha.set(STAGE2, "on", changed=self.t0)
        for m in range(1, 60):
            self.tick(m * 60)
        self.ha.set(AWAY, "off")
        self.tick(61 * 60)
        self.assertEqual({e for e, _ in self.ha.writes}, {TARGET})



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

    def start(self, enabled=True, target=TARGET, migrate=None):
        app = ThermalBattery()
        wire(app, self.ha)
        orig = self.ha.call_service

        def call(svc, **kw):
            if svc == "number/set_value":
                self.order.append(("write", kw["entity_id"], kw["value"]))
            orig(svc, **kw)
        app.call_service = call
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
        app._refresh_weather = Mock(
            side_effect=lambda k: self.order.append("weather"))
        app._startup_cycle = Mock(
            side_effect=lambda: self.order.append("plan"))
        app._recover_stuck_setpoints = Mock()
        if migrate is not None:
            app._migrate_margin = migrate
        app.initialize()
        app.live = {"zones": {}}
        app._in_window = lambda now: False
        return app

    def owed(self, value=35.0, entity=TARGET):
        self.ha.set(entity, value)
        self.seed("tank_boost", {"owe": True, "entity": entity,
                                 "normal": 27.8,
                                 "set": [value, time.time() - 60]})

    def test_persisted_debt_restored_before_planning(self):
        self.owed()
        self.ha.set(AWAY, "off")
        self.app = app = self.start(
            migrate=Mock(side_effect=lambda: self.order.append("migrate")))
        self.assertEqual(self.order[:3],
                         [("write", TARGET, 27.8), "migrate", "weather"])
        self.assertFalse(app._quiesced())       # not read back yet
        app._tank_boost(time.time())
        self.assertFalse(app._kv_get("tank_boost")["owe"])
        self.assertTrue(app._quiesced())

    def test_reload_with_boost_disabled_and_changed_entity(self):
        other = "number.other_tank_target"
        self.owed(entity=TARGET)
        app = self.start(enabled=False, target=other)
        self.assertEqual(self.ha.writes, [(TARGET, 27.8)])
        app._tank_boost(time.time())
        self.assertFalse(app._kv_get("tank_boost")["owe"])

    def test_unowned_boost_restored_and_reported(self):
        self.ha.set(TARGET, 33.0)
        app = self.start()
        self.assertEqual(self.ha.writes, [(TARGET, 27.8)])
        ev = app._db.execute("SELECT event, detail FROM events WHERE"
                             " event='tank_unowned_boost'").fetchall()
        self.assertEqual(ev, [("tank_unowned_boost", "33.0")])
        self.assertTrue(any(c.kwargs.get("level") == "WARNING"
                            for c in app.log.call_args_list))

    def test_normal_target_and_no_debt_writes_nothing(self):
        self.start()
        self.assertEqual(self.ha.writes, [])

    def test_legacy_live_boost_flag_is_honoured(self):
        self.ha.set(TARGET, 35.0)
        self.seed("live", {"boost_active": True, "zones": {}})
        app = self.start(enabled=True)
        self.assertEqual(self.ha.writes, [(TARGET, 27.8)])
        self.assertTrue(app._kv_get("tank_boost")["owe"])

    def test_terminate_with_rejected_restore_keeps_debt(self):
        self.owed()
        self.ha.apply = False
        app = self.start()
        self.ha.reject = True
        app.terminate()                      # must not raise
        self.assertTrue(app._kv_get("tank_boost")["owe"])
        app._db.close()
        self.ha.reject, self.ha.apply = False, True
        self.order.clear()
        self.start()
        self.assertEqual(self.order[0], ("write", TARGET, 27.8))

    def test_terminate_dispatches_but_keeps_debt(self):
        self.owed()
        self.ha.apply = False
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
        self.assertEqual(app._margin("z", time.time()), (0.5, 0))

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
        # scored row classified; unscored stays NULL (scored later)
        self.assertEqual(rows, {"2026-12-02": "", "2026-12-03": None})


class MarginExclusionTests(unittest.TestCase):
    def setUp(self):
        self.app = app = db_app()
        app.margin_days, app.margin_quantile = 7, 0.9
        app.margin_min_n, app.margin_default, app.margin_max = 5, 0.5, 1.0
        app.margin_settle_h = 48
        app.tz = dt.timezone(dt.timedelta(hours=-7))
        app.grade_time = dt.time(9, 0)
        app.log = Mock()
        app._migrate_margin()          # adds decisions.excluded
        self.now = 100 * 86400

    def decision(self, cid, zone, issued, err, excluded=None):
        self.app._db.execute(
            "INSERT INTO decisions (cycle_id, zone, issued_ts, hind_low,"
            " actual_low, excluded) VALUES (?,?,?,?,?,?)",
            (cid, zone, issued, 12.5 + err, 12.5, excluded))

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
        self.decision("h2", "ski", self.now - 3 * 86400 + 60, 1.0,
                      "home mode within 48h")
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

    def test_home_mode_from_settle_window_through_grade_end(self):
        app = self.app
        ce = self.now + 86400
        issued = self.now + 5 * 3600
        app._db.execute("INSERT INTO cycles (cycle_id, zone, reason) VALUES"
                        " ('c', 'ski', 'home mode; coasting (no heat added,"
                        " low 19.3)')")
        self.assertEqual(app._margin_exclusion("c", "ski", issued, ce),
                         "home mode")
        app._db.execute("INSERT INTO cycles (cycle_id, zone, reason) VALUES"
                        " ('d', 'ski', 'slab-controlled: k held')")
        self.assertEqual(app._margin_exclusion("d", "ski", issued, ce), "")
        app._db.execute("INSERT INTO samples (ts, zone, away) VALUES"
                        " (?, 'ski', 0)", (issued - 60 * 3600,))
        self.assertEqual(app._margin_exclusion("d", "ski", issued, ce), "")
        app._db.execute("INSERT INTO samples (ts, zone, away) VALUES"
                        " (?, 'ski', 0)", (ce - 600,))   # home after issue
        self.assertEqual(app._margin_exclusion("d", "ski", issued, ce),
                         "home mode within 48h")
        self.assertEqual(app._margin_exclusion("d", "main", issued, ce), "")

    def test_migration_resumes_from_unclassified_rows(self):
        app = self.app
        issued = int(dt.datetime(2026, 11, 29, 12, tzinfo=app.tz).timestamp())
        self.decision("2026-11-29", "ski", issued, 2.1)
        self.decision("2026-12-02", "ski", issued + 3 * 86400, 0.2)
        app._db.execute("INSERT INTO cycles (cycle_id, zone, reason) VALUES"
                        " ('2026-11-29', 'ski', 'home mode')")
        app._migrate_margin()
        rows = dict(app._db.execute(
            "SELECT cycle_id, excluded FROM decisions").fetchall())
        self.assertEqual(rows, {"2026-11-29": "home mode", "2026-12-02": ""})
        # interrupted / new unclassified rows: the next start picks them up
        app._db.execute("UPDATE decisions SET excluded=NULL WHERE"
                        " cycle_id='2026-12-02'")
        app._migrate_margin()
        self.assertEqual(app._db.execute(
            "SELECT excluded FROM decisions WHERE cycle_id='2026-12-02'"
        ).fetchone()[0], "")
        self.assertIsNone(app._kv_get("margin_excl_v1"))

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

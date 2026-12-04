import datetime as dt
import sqlite3
import sys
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
DIFF = "number.aeco_1988_backup_differential"


def db_app():
    app = ThermalBattery()
    app._db = sqlite3.connect(":memory:", check_same_thread=False)
    app._db_lock = threading.Lock()
    app._init_db()
    return app


class BoostBackupDiffTests(unittest.TestCase):
    """The backup differential goes up before the tank target and back
    only after the target is restored, confirmed by read-back."""

    def setUp(self):
        self.ha = {TARGET: 27.8, TANK: 30.0, DIFF: 8.0}
        self.apply = True       # does the ECO-0600 take our writes?
        self.writes = []
        self.app = self.make_app()

    def make_app(self, bdiff=None):
        app = db_app()
        app.boost_enabled = True
        app.boost_entity, app.boost_tank_entity = TARGET, TANK
        app.boost_temp, app.boost_normal, app.boost_ahead = 35.0, 27.8, 6.0
        app.diff_entity, app.diff_boost, app.diff_normal = DIFF, 15.0, 8.0
        app._bdiff = bdiff or {"normal": None, "active": False, "set": None,
                               "tries": 0}
        app._in_window = lambda now: True
        app._read = lambda e: (self.ha.get(e), 10)
        app._event = Mock()
        app._set_problem = Mock()
        app._mqtt = None
        app.live = {"zones": {"z": {"session": {"start": 0},
                                    "capped": True}}}

        def call_service(svc, entity_id, value):
            self.writes.append((entity_id, value))
            if self.apply:
                self.ha[entity_id] = value
        app.call_service = call_service
        return app

    def tick(self, now, away=True, backup=False):
        self.app._tank_boost(away, backup, now)

    def test_differential_confirmed_before_target_rises(self):
        self.tick(0)
        self.assertEqual(self.writes, [(DIFF, 15.0)])
        self.tick(30)
        self.assertEqual(self.writes[1], (TARGET, 35.0))   # tank 30 + 6 > 35
        self.assertTrue(self.app.live["boost_active"])
        self.assertTrue(self.app._kv_get("boost_diff")["active"])

    def test_restore_target_first_then_learned_normal_differential(self):
        self.ha[DIFF] = 9.0      # someone's normal isn't the config default
        self.tick(0)
        self.tick(30)
        self.writes.clear()
        self.apply = False       # the target write hasn't landed yet
        self.tick(60, away=False)
        self.assertEqual(self.writes, [(TARGET, 27.8)])
        self.tick(90, away=False)
        self.assertEqual(len(self.writes), 1)   # diff waits for the target
        self.ha[TARGET] = 27.8
        self.apply = True
        self.tick(120, away=False)
        self.assertFalse(self.app.live["boost_active"])
        self.assertEqual(self.writes[-1], (DIFF, 9.0))
        self.tick(150, away=False)
        self.assertFalse(self.app._bdiff["active"])
        self.assertFalse(self.app._kv_get("boost_diff")["active"])
        self.app._set_problem.assert_called_with("backup_diff", False)

    def test_every_restore_reason_restores_the_differential(self):
        for kw in ({"away": False}, {"backup": True}):
            self.setUp()
            self.tick(0)
            self.tick(30)
            for t in (60, 90, 120):
                self.tick(t, **kw)
            self.assertEqual(self.ha, {TARGET: 27.8, TANK: 30.0, DIFF: 8.0})
            self.assertFalse(self.app._bdiff["active"])
        self.setUp()
        self.tick(0)
        self.tick(30)
        self.app._in_window = lambda now: False      # window end
        for t in (60, 90, 120):
            self.tick(t)
        self.assertEqual(self.ha[DIFF], 8.0)

    def test_unconfirmed_writes_retry_every_five_minutes_then_alert(self):
        self.apply = False
        self.app._bdiff.update(normal=8.0, active=True)
        self.ha[DIFF] = 15.0
        self.app.live = {"zones": {}, "boost_active": False}
        self.tick(0)
        self.tick(299)
        self.assertEqual(self.writes, [(DIFF, 8.0)])
        for t in (300, 600, 900):
            self.tick(t)
        self.assertEqual(len(self.writes), 4)
        self.app._set_problem.assert_called_once()
        self.assertEqual(self.app._set_problem.call_args[0][:2],
                         ("backup_diff", True))

    def test_target_never_rises_while_differential_unconfirmed(self):
        self.apply = False
        for t in (0, 30, 400):
            self.tick(t)
        self.assertNotIn(TARGET, [e for e, _ in self.writes])

    def test_boosted_value_is_never_learned_as_normal(self):
        # kv lost / crash after the write: entity still shows the boost value
        self.ha[DIFF] = 15.0
        self.tick(0)
        self.assertEqual(self.app._bdiff["normal"], None)
        self.assertEqual(self.app._diff_normal_value(), 8.0)
        self.assertTrue(self.app._bdiff["active"])   # so it gets restored
        # a reload mid-boost doesn't relearn either
        self.ha[DIFF] = 8.0
        self.tick(30)
        self.tick(60)
        self.app = self.make_app(self.app._kv_get("boost_diff"))
        self.app.live["boost_active"] = True
        self.tick(90)
        self.assertEqual(self.app._diff_normal_value(), 8.0)

    def test_crash_recovery_restores_differential_from_kv(self):
        self.ha[DIFF] = 15.0
        self.app = self.make_app({"normal": 8.5, "active": True,
                                  "set": [15.0, 0], "tries": 0})
        self.app.live = {"zones": {}, "boost_active": False}
        self.tick(10000)
        self.assertEqual(self.writes, [(DIFF, 8.5)])

    def test_terminate_restores_target_then_differential(self):
        self.tick(0)
        self.tick(30)
        self.writes.clear()
        self.app.live["zones"]["z"]["session"] = None
        self.app.terminate()
        self.assertEqual(self.writes, [(TARGET, 27.8), (DIFF, 8.0)])
        # flags kept so the next start confirms both
        self.assertTrue(self.app._kv_get("live")["boost_active"])
        self.assertTrue(self.app._kv_get("boost_diff")["active"])

    def test_no_differential_entity_keeps_old_behaviour(self):
        self.app.diff_entity = None
        self.tick(0)
        self.assertEqual(self.writes, [(TARGET, 35.0)])


class MarginExclusionTests(unittest.TestCase):
    def setUp(self):
        self.app = app = db_app()
        app.margin_days, app.margin_quantile = 7, 0.9
        app.margin_min_n, app.margin_default, app.margin_max = 5, 0.5, 1.0
        app.margin_settle_h = 48
        app.tz = dt.timezone(dt.timedelta(hours=-7))
        app.grade_time = dt.time(9, 0)
        app.log = Mock()
        app._kv_set("margin_excl_v1", True)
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

    def test_margin_ignores_excluded_nights(self):
        for i in range(5):
            self.decision("c%d" % i, "ski", self.now - (i + 1) * 86400, 0.1,
                          "" if i else None)
        self.decision("h1", "ski", self.now - 2 * 86400 + 60, 2.1,
                      "home mode")
        self.decision("h2", "ski", self.now - 3 * 86400 + 60, 1.0,
                      "home mode within 48h")
        m, n = self.app._margin("ski", self.now)
        self.assertEqual(n, 5)
        self.assertAlmostEqual(m, 0.1)

    def test_home_mode_and_settle_window_exclude_a_night(self):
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
                        " (?, 'ski', 0)", (issued - 28 * 3600,))
        self.assertEqual(app._margin_exclusion("d", "ski", issued, ce),
                         "home mode within 48h")
        self.assertEqual(app._margin_exclusion("d", "main", issued, ce), "")

    def test_backfill_classifies_old_scored_nights_once(self):
        app = self.app
        app._db.execute("DELETE FROM kv")
        issued = int(dt.datetime(2026, 11, 29, 12, tzinfo=app.tz).timestamp())
        self.decision("2026-11-29", "ski", issued, 2.1)
        self.decision("2026-12-02", "ski", issued + 3 * 86400, 0.2)
        app._db.execute("INSERT INTO cycles (cycle_id, zone, reason) VALUES"
                        " ('2026-11-29', 'ski', 'home mode')")
        app._backfill_margin_excl()
        rows = dict(app._db.execute(
            "SELECT cycle_id, excluded FROM decisions").fetchall())
        self.assertEqual(rows, {"2026-11-29": "home mode", "2026-12-02": ""})
        app._db.execute("UPDATE decisions SET excluded=NULL")
        app._backfill_margin_excl()          # kv-guarded: runs once
        self.assertIsNone(app._db.execute(
            "SELECT excluded FROM decisions LIMIT 1").fetchone()[0])


if __name__ == "__main__":
    unittest.main()

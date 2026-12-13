import datetime as dt
import sys
import types
import unittest
from unittest.mock import Mock, patch

import tb_plan
import tb_slab


with patch.dict(sys.modules, {
    "appdaemon": types.ModuleType("appdaemon"),
    "appdaemon.plugins": types.ModuleType("appdaemon.plugins"),
    "appdaemon.plugins.hass": types.ModuleType("appdaemon.plugins.hass"),
    "appdaemon.plugins.hass.hassapi": types.SimpleNamespace(Hass=object),
    "requests": types.ModuleType("requests"),
}):
    from thermal_battery import ThermalBattery


class WindowPlanningTests(unittest.TestCase):
    def setUp(self):
        params = tb_slab.default_params()
        params.update(sa=0.0, ss=0.0, h=0.08)
        self.zone = {
            "name": "bedroom", "params": params, "state": [12.0, 15.0, 0.0],
            "rate": 200.0, "target": 13.0, "load": 1,
            "max_run_min": 480.0, "night_start": 22 * 3600,
            "cycle_end": 33 * 3600,
        }
        self.future = [
            {"t": t, "Tout": -5.0, "I": 0.0, "q": 0.0}
            for t in range(9 * 3600, 33 * 3600, tb_slab.STEP)
        ]
        self.temps = {
            t: -abs(t / 3600 - 14)
            for t in range(11 * 3600, 19 * 3600, 3600)
        }

    def choose(self, duty=1.0, zones=None):
        return tb_plan.choose_window(
            zones or [self.zone], self.future, self.temps,
            11 * 3600, 19 * 3600, 5, 8, 3, duty)

    def test_warmest_five_hours_remain_when_sufficient(self):
        choice = self.choose()
        self.assertEqual((choice["start"], choice["end"]),
                         (12 * 3600, 17 * 3600))
        self.assertFalse(choice["results"]["bedroom"]["capped"])

    def test_backup_downtime_requires_eight_hour_window(self):
        choice = self.choose(duty=0.7)
        self.assertEqual((choice["start"], choice["end"]),
                         (11 * 3600, 19 * 3600))
        self.assertGreaterEqual(
            choice["results"]["bedroom"]["low_with"], self.zone["target"])

    def test_insufficient_capacity_is_reported_at_maximum_window(self):
        choice = self.choose(duty=0.5)
        self.assertEqual(choice["hours"], 8)
        self.assertTrue(choice["results"]["bedroom"]["capped"])
        self.assertGreater(choice["deficit"], 0)

    def test_large_zones_cannot_be_planned_concurrently(self):
        zones = [
            dict(self.zone, name="main", load=2),
            dict(self.zone, name="basement", load=2),
        ]
        choice = self.choose(zones=zones)
        self.assertEqual(choice["hours"], 8)
        self.assertTrue(choice["results"]["basement"]["capped"])
        concurrent = self.choose(zones=[
            dict(z, load=1) for z in zones
        ])
        self.assertEqual(concurrent["hours"], 5)
        self.assertFalse(any(r["capped"]
                             for r in concurrent["results"].values()))

    def test_explicit_runtime_limit_survives_wider_window(self):
        self.zone["max_run_min"] = 240
        choice = self.choose(duty=0.7)
        self.assertTrue(choice["results"]["bedroom"]["capped"])
        self.assertLessEqual(choice["results"]["bedroom"]["need"], 1600)

    def test_missing_window_forecast_is_not_assumed_warm(self):
        self.temps = {}
        self.assertIsNone(self.choose())


class AvailabilityAndCalibrationTests(unittest.TestCase):
    def test_backup_duty_includes_pause_and_excludes_completed_charges(self):
        events = []
        for i in range(4):
            start = i * 68 * 60
            events.append((start, "bedroom", "session_start", ""))
            events.append((start + 46 * 60, "bedroom", "session_end",
                           "backup running delivered=200"))
        events.extend([
            (400 * 60, "other", "session_start", ""),
            (410 * 60, "other", "session_end", "budget reached"),
            (450 * 60, "other", "session_start", ""),
        ])
        self.assertAlmostEqual(
            tb_plan.backup_duty(sorted(events), 20), 46 / 68)

    def test_too_few_backup_observations_preserve_full_availability(self):
        self.assertEqual(tb_plan.backup_duty([
            (0, "room", "session_start", ""),
            (46 * 60, "room", "session_end", "backup running"),
            (68 * 60, "room", "session_start", ""),
        ], 20), 1.0)

    def test_quantile_does_not_round_below_recent_optimistic_error(self):
        errors = [0.1, 0.2, 0.3, 0.4, 0.5, 0.99]
        self.assertEqual(tb_slab.error_margin(errors, 0.9, 5, 0.5, 1), 0.99)
        self.assertEqual(
            tb_slab.error_margin(errors + [1.8], 0.9, 5, 0.5, 1), 1)
        self.assertEqual(
            tb_slab.error_margin([-0.5] * 6, 0.9, 5, 0.5, 1), 0)
        self.assertEqual(tb_slab.error_margin(errors[:2], 0.9, 5, 0.5, 1), 0.5)


class ChargeSafetyTests(unittest.TestCase):
    def setUp(self):
        self.app = ThermalBattery()
        self.app.charge_setpoint = 22
        self.app.override_grace_s = 120
        self.app.live = {"window_end": 10000}
        self.app._end_session = Mock()
        self.zone = {"name": "bedroom", "max_run_min": 480}
        self.state = {
            "session": {"start": 0, "set_at": 0}, "run_min": 100,
            "capped": True, "budget": 100, "delivered": 200, "unplanned": 0,
        }

    def supervise(self, away=True, backup=False, now=3000):
        self.app._supervise(self.zone, self.state,
                            {"setpoint": 22}, away, backup, now)

    def test_capacity_estimate_is_not_a_completed_heat_goal(self):
        self.supervise()
        self.app._end_session.assert_not_called()
        self.state["capped"] = False
        self.supervise()
        self.app._end_session.assert_called_once_with(
            "bedroom", "budget reached", restore=True)

    def test_backup_still_stops_capped_zone_immediately(self):
        self.supervise(backup=True)
        self.app._end_session.assert_called_once_with(
            "bedroom", "backup running", restore=True, done=False)

    def test_window_and_runtime_limits_still_stop_capped_zone(self):
        self.supervise(now=10000)
        self.app._end_session.assert_called_once_with(
            "bedroom", "window end", restore=True)
        self.app._end_session.reset_mock()
        self.state["run_min"] = 480
        self.supervise()
        self.app._end_session.assert_called_once_with(
            "bedroom", "max run", restore=True)

    def test_capped_zone_resumes_only_after_existing_backup_cooldown(self):
        app = self.app
        app.dry_run = False
        app.zones = [dict(self.zone, load=1)]
        app.max_load = 3
        app.min_session_min = 30
        app.min_charge = 20
        app.away_setpoint = 12
        app.backup_cooldown_min = 20
        app._any_live = lambda: True
        app._is_live = lambda name: True
        app._in_window = lambda *args: True
        app._climate = lambda z: {"setpoint": 12}
        app._apply = Mock()
        app._event = Mock()
        self.state.update(session=None, done=False, restore=None,
                          call_start=None)
        app.live.update(plan_hdh=100, zones={"bedroom": self.state})
        app._backup_clear_since = 1799
        app._maybe_start_sessions(True, True, 3000)
        app._apply.assert_not_called()
        app._backup_clear_since = 1801
        app._maybe_start_sessions(True, False, 3000)
        app._apply.assert_not_called()
        app._backup_clear_since = 1799
        app._maybe_start_sessions(True, False, 3000)
        app._apply.assert_called_once()
        self.assertIsNotNone(self.state["session"])

    def test_reload_replans_without_replacing_first_scored_decision(self):
        cs = dt.datetime(2026, 11, 22, 9, tzinfo=dt.timezone.utc)
        app = self.app
        app.window_hours = 5
        app.window_max_hours = 8
        app.zones = [self.zone]
        app.live.update(
            cycle_id="2026-11-22", cycle_start=cs.timestamp(), plan_hdh=100,
            window_max_hours=8, slab_decided=True, slab_ts=3000,
            zones={"bedroom": self.state})
        app._cycle_bounds = lambda: (cs, cs + dt.timedelta(days=1))
        app._event = Mock()
        app._make_plan = Mock()
        app._startup_cycle()
        self.assertIsNone(app.live["slab_ts"])
        self.assertTrue(app.live["slab_decided"])
        app._make_plan.assert_not_called()


class StaleStartTests(unittest.TestCase):
    """2026-12-12: a tick stalled ~3 min behind the slab refit, so the
    charge start was stamped with the tick's stale start time; the next
    (queued) tick read HA still at 12 a few ms after the 22 write, called
    it a manual override, and left main_floor at 22 all night."""

    def setUp(self):
        app = self.app = ThermalBattery()
        self.clock = [1000.0]
        app._time = lambda: self.clock[0]
        app.dry_run = True
        app.live_zones = {"main_floor"}
        app.charge_setpoint, app.away_setpoint = 22.0, 12.0
        app.override_grace_s, app.orphan_reset_s = 120.0, 300.0
        app.max_load, app.min_session_min, app.min_charge = 3, 30, 20
        app.backup_cooldown_min, app._backup_clear_since = 20, -10 ** 6
        app.notify_services = []
        for attr in ("call_service", "_event", "log", "_push", "_kv_set"):
            setattr(app, attr, Mock())
        app._kv_get = Mock(return_value=None)
        app._any_live = lambda: True
        app._in_window = lambda *a: True
        self.zone = {"name": "main_floor", "climate": "climate.main_floor",
                     "load": 2, "max_run_min": 480}
        self.other = {"name": "ski_room", "climate": "climate.ski_room",
                      "load": 1, "max_run_min": 480}
        app.zones = [self.zone]
        app.zmap = {z["name"]: z for z in (self.zone, self.other)}
        self.zs = {"budget": 2700, "delivered": 0.0, "unplanned": 0.0,
                   "run_min": 0.0, "session": None, "done": False,
                   "call_start": None, "invalid": [], "restore": None,
                   "stop_reason": None}
        app.live = {"plan_hdh": 500, "window_end": 10 ** 9,
                    "zones": {"main_floor": self.zs,
                              "ski_room": dict(self.zs)}}
        self.sp = 12.0
        app._climate = lambda z: {"setpoint": self.sp}

    def writes(self):
        return [kw["temperature"] for args, kw
                in self.app.call_service.call_args_list
                if args[0] == "climate/set_temperature"]

    def supervise(self, t, sp, away=True):
        self.clock[0], self.sp = t, sp
        if self.zs["session"]:
            self.app._supervise(self.zone, self.zs, {"setpoint": sp},
                                away, False, t)

    def start_after_stall(self):
        # tick started at 1000; the slab work kept it busy until 1290
        self.clock[0] = 1290.0
        self.app._maybe_start_sessions(True, False, 1000.0)
        self.assertEqual(self.writes(), [22.0])
        self.assertEqual(self.zs["session"]["set_at"], 1290.0)

    def test_stale_tick_start_is_not_a_manual_override(self):
        self.start_after_stall()
        self.supervise(1290.04, 12.0)   # queued tick, HA not updated yet
        self.supervise(1320.0, 12.0)
        self.supervise(1322.0, 22.0)
        self.supervise(1600.0, 22.0)
        self.assertIsNotNone(self.zs["session"])
        self.assertTrue(self.zs["session"]["confirmed"])
        self.assertEqual(self.writes(), [22.0])
        self.assertNotIn("override during charge 12.0", self.zs["invalid"])

    def test_write_that_never_shows_is_resent_then_restored(self):
        self.start_after_stall()
        self.app._alert = Mock()
        self.supervise(1420.0, 12.0)    # past grace: resend
        self.assertEqual(self.writes(), [22.0, 22.0])
        self.supervise(1500.0, 12.0)    # within the new grace
        self.assertEqual(self.writes(), [22.0, 22.0])
        self.supervise(1545.0, 12.0)
        self.assertEqual(self.writes(), [22.0, 22.0, 22.0])
        self.supervise(1670.0, 12.0)    # third write never showed: give up
        self.assertIsNone(self.zs["session"])
        self.assertEqual(self.writes()[-1], 12.0)
        self.assertIsNotNone(self.zs["restore"])
        self.app._alert.assert_called_once()

    def test_genuine_override_after_confirmation_is_left_alone(self):
        self.start_after_stall()
        self.supervise(1295.0, 22.0)
        self.app._track_cmd("main_floor", 22.0)
        self.supervise(1500.0, 21.5)    # Stefan turns it down
        self.assertIsNone(self.zs["session"])
        self.assertEqual(self.zs["stop_reason"], "manual override")
        self.assertEqual(self.writes(), [22.0])
        self.app._track_cmd("main_floor", 21.5)
        self.app._track_cmd("main_floor", 22.0)   # ...then back up to 22
        for t in (1600.0, 2000.0, 3000.0):
            self.clock[0] = t
            self.app._reset_orphan(self.zone, self.zs, {"setpoint": 22.0},
                                   True)
        self.assertEqual(self.writes(), [22.0])

    def orphan(self, t, sp=22.0, away=True, zone=None):
        self.clock[0] = t
        z = zone or self.zone
        self.app._reset_orphan(z, self.app.live["zones"][z["name"]],
                               {"setpoint": sp}, away)

    def test_orphaned_charge_setpoint_is_reset(self):
        self.app._alert = Mock()
        self.app._apply(self.zone, 22.0, "charge start")
        self.app._track_cmd("main_floor", 22.0)
        self.orphan(1060.0)
        self.orphan(1300.0)
        self.assertEqual(self.writes(), [22.0])
        self.orphan(1361.0)
        self.assertEqual(self.writes(), [22.0, 12.0])
        self.assertIsNotNone(self.zs["restore"])
        self.app._alert.assert_called_once()

    def test_orphan_reset_leaves_people_home_mode_and_shadow_zones(self):
        self.app._apply(self.zone, 22.0, "charge start")
        self.orphan(5000.0, away=False)
        self.orphan(9000.0, away=False)       # bdl_modes owns home/preheat
        self.orphan(9100.0, sp=21.5)          # a person's setpoint
        self.orphan(9500.0, sp=21.5)
        self.app._apply(self.other, 22.0, "probe", force=True)
        self.orphan(9600.0, zone=self.other)  # not a live zone
        self.orphan(9999.0, zone=self.other)
        self.app._apply(self.zone, 12.0, "charge end")
        self.orphan(10000.0)                  # 22 that we didn't write
        self.orphan(11000.0)
        self.assertEqual(self.writes(), [22.0, 22.0, 12.0])


if __name__ == "__main__":
    unittest.main()

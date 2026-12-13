import copy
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
        app._is_away = lambda: True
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
        self.away = True
        self.kv = {}
        self.calls = []
        app._time = lambda: self.clock[0]
        app._is_away = lambda: self.away
        app.dry_run = True
        app.live_zones = {"main_floor"}
        app.charge_setpoint, app.away_setpoint = 22.0, 12.0
        app.override_grace_s, app.orphan_reset_s = 120.0, 300.0
        app.max_load, app.min_session_min, app.min_charge = 3, 30, 20
        app.backup_cooldown_min, app._backup_clear_since = 20, -10 ** 6
        app.probe_enabled, app.probe_lead_min = True, 90
        app.probe_recent_min, app.probe_max_min = 120, 10
        app.probe_after_front_min = 5
        app.notify_services = []
        for attr in ("_event", "log", "_push", "_set_problem"):
            setattr(app, attr, Mock())
        app._kv_get = lambda k: copy.deepcopy(self.kv.get(k))
        app._kv_set = lambda k, v: self.kv.__setitem__(k, copy.deepcopy(v))
        app.call_service = self._call
        app._any_live = lambda: True
        app._in_window = lambda *a: True
        app._save_live = Mock()
        self.zone = {"name": "main_floor", "climate": "climate.main_floor",
                     "load": 2, "max_run_min": 480}
        self.other = {"name": "ski_room", "climate": "climate.ski_room",
                      "load": 2, "max_run_min": 480}
        app.zones = [self.zone]
        app.zmap = {z["name"]: z for z in (self.zone, self.other)}
        app.live = {"plan_hdh": 500, "window_end": 10 ** 9,
                    "window_start": 0, "zones": {
                        n: {"budget": 2700, "delivered": 0.0,
                            "unplanned": 0.0, "run_min": 0.0,
                            "session": None, "done": False,
                            "call_start": None, "invalid": [],
                            "restore": None, "stop_reason": None}
                        for n in ("main_floor", "ski_room")}}
        self.zs = app.live["zones"]["main_floor"]
        # HA's view: setpoint and when it last reported (last_updated)
        self.ha = {"main_floor": [12.0, 0.0], "ski_room": [12.0, 0.0]}
        app._climate = lambda z: {"setpoint": self.ha[z["name"]][0],
                                  "ts": self.ha[z["name"]][1],
                                  "available": True}

    def _call(self, svc, **kw):
        # the journal as it stood when the write went out
        self.calls.append((svc, kw.get("entity_id"), kw.get("temperature"),
                           copy.deepcopy(self.kv.get("last_cmd"))))

    def writes(self, entity="climate.main_floor"):
        return [c[2] for c in self.calls
                if c[0] == "climate/set_temperature" and c[1] == entity]

    def at(self, t, sp=None, name="main_floor"):
        """Clock to t; HA reports `sp` now (None: no new report)."""
        self.clock[0] = t
        if sp is not None:
            self.ha[name] = [sp, t]

    def supervise(self, t, now=None, sp=None):
        self.at(t, sp)
        if self.zs["session"]:
            c = self.app._climate(self.zone)
            self.app._supervise(self.zone, self.zs, c, True, False,
                                t if now is None else now)

    def step(self, t, sp=None, away=True, zone=None):
        z = zone or self.zone
        self.at(t, sp, z["name"])
        self.app._supervise_zone(z, self.app.live["zones"][z["name"]],
                                 self.app._climate(z), away, False, t)

    def start_after_stall(self):
        # the tick started at 1000; the slab decision kept it busy to 1290
        self.clock[0] = 1290.0
        self.app._maybe_start_sessions(True, False, 1000.0)
        self.assertEqual(self.writes(), [22.0])

    def test_stale_tick_start_is_not_a_manual_override(self):
        self.start_after_stall()
        # queued tick 40 ms later: HA still shows the old 12
        self.supervise(1290.04, now=1290.04)
        self.assertNotEqual(self.zs["stop_reason"], "manual override")
        self.assertIsNotNone(self.zs["session"])
        self.supervise(1292.0, sp=22.0)
        self.supervise(1600.0)
        self.assertIsNotNone(self.zs["session"])
        self.assertEqual(self.writes(), [22.0])
        self.zs["delivered"] = 2700.0
        self.supervise(1700.0)
        self.assertEqual(self.zs["stop_reason"], "budget reached")
        self.assertEqual(self.writes(), [22.0, 12.0])   # no 22 left behind

    def test_charge_write_journals_the_owed_restore_first(self):
        self.start_after_stall()
        journal = (self.calls[0][3] or {}).get("main_floor")
        self.assertIsNotNone(journal)
        self.assertEqual(journal["sp"], 22.0)
        self.assertTrue(journal["owe"])

    def test_write_that_never_shows_is_resent_then_restored(self):
        self.start_after_stall()
        self.app._alert = Mock()
        self.supervise(1420.0)          # past grace, still 12: resend
        self.assertEqual(self.writes(), [22.0, 22.0])
        self.supervise(1500.0)          # within the new grace
        self.assertEqual(self.writes(), [22.0, 22.0])
        self.supervise(1545.0)
        self.assertEqual(self.writes(), [22.0, 22.0, 22.0])
        self.supervise(1670.0)          # third write never showed: give up
        self.assertIsNone(self.zs["session"])
        self.assertEqual(self.writes(), [22.0, 22.0, 22.0, 12.0])
        self.assertIsNotNone(self.zs["restore"])
        self.app._alert.assert_called_once()

    def test_restore_confirms_only_a_minute_after_the_write(self):
        self.start_after_stall()
        self.app._end_session("main_floor", "window end", restore=True)
        self.step(1300.0)               # 12 read 10 s after the 12 write
        self.assertIsNotNone(self.zs["restore"])
        self.assertEqual(self.app._active_load(), 2)
        self.step(1360.0, sp=22.0)      # the late charge write lands
        self.assertEqual(self.writes(), [22.0, 12.0, 12.0])
        self.step(1365.0, sp=12.0)
        self.assertIsNotNone(self.zs["restore"])
        self.step(1425.0)               # 12, CONFIRM_S after our write
        self.assertIsNone(self.zs["restore"])
        self.assertEqual(self.app._active_load(), 0)

    def test_late_22_after_a_confirmed_restore_is_reset(self):
        self.app._alert = Mock()
        self.start_after_stall()
        self.app._end_session("main_floor", "window end", restore=True)
        self.step(1360.0)
        self.assertIsNone(self.zs["restore"])
        self.step(1500.0, sp=22.0)      # an earlier charge write lands late
        self.step(1799.0)
        self.assertEqual(self.writes(), [22.0, 12.0])
        self.step(1801.0)
        self.assertEqual(self.writes(), [22.0, 12.0, 12.0])
        self.app._alert.assert_called_once()

    def test_22_long_after_a_confirmed_restore_is_left_alone(self):
        self.start_after_stall()
        self.app._end_session("main_floor", "window end", restore=True)
        self.step(1360.0)
        self.step(1290.0 + 1800)        # LATE_WRITE_S at 12: debt cleared
        self.step(4000.0, sp=22.0)      # a person
        for t in (4400.0, 9000.0):
            self.step(t)
        self.assertEqual(self.writes(), [22.0, 12.0])

    def test_stuck_restore_keeps_its_load_slot_and_warns(self):
        self.start_after_stall()
        self.supervise(1292.0, sp=22.0)
        self.app._end_session("main_floor", "window end", restore=True)
        for t in range(1360, 1292 + 1900, 61):
            self.step(float(t))         # HBX never takes the 12
        self.assertIsNotNone(self.zs["restore"])
        self.assertEqual(self.app._active_load(), 2)
        warn = [c for c in self.app.log.call_args_list
                if "unresolved" in c[0][0]]
        self.assertEqual(len(warn), 1)

    def test_unavailable_restore_keeps_retrying(self):
        self.start_after_stall()
        self.supervise(1292.0, sp=22.0)
        self.app._end_session("main_floor", "window end", restore=True)
        self.ha["main_floor"] = [None, 1300.0]
        self.clock[0] = 1400.0
        self.app._verify_restore(self.zone, self.zs,
                                 self.app._climate(self.zone), 1400.0)
        self.assertIsNotNone(self.zs["restore"])
        self.assertEqual(self.writes(), [22.0, 12.0, 12.0])

    def test_confirmed_charge_turned_down_is_an_override_at_once(self):
        self.clock[0] = 1290.0
        self.app._maybe_start_sessions(True, False, 1290.0)
        self.supervise(1292.0, sp=22.0)
        self.supervise(1300.0, sp=12.0)  # a person, within the grace
        self.assertIsNone(self.zs["session"])
        self.assertEqual(self.zs["stop_reason"], "manual override")
        self.assertEqual(self.writes(), [22.0])

    def test_person_21_5_then_22_is_never_reset(self):
        self.start_after_stall()
        self.step(1300.0, sp=21.5)       # before HA ever showed our 22
        self.assertIsNone(self.zs["session"])
        self.assertEqual(self.zs["stop_reason"], "manual override")
        self.step(1400.0, sp=22.0)       # ...then the person picks 22
        for t in (1800.0, 3000.0, 9000.0):
            self.step(t)
        self.assertEqual(self.writes(), [22.0])

    def test_orphaned_charge_setpoint_is_reset(self):
        self.app._alert = Mock()
        self.start_after_stall()
        self.step(1292.0, sp=22.0)
        self.zs["session"] = None        # ended without a restore (bug)
        self.step(1300.0)
        self.step(1590.0)
        self.assertEqual(self.writes(), [22.0])
        self.step(1601.0)
        self.assertEqual(self.writes(), [22.0, 12.0])
        self.assertIsNotNone(self.zs["restore"])
        self.app._alert.assert_called_once()

    def test_orphan_reset_leaves_home_mode_alone(self):
        self.start_after_stall()
        self.step(1292.0, sp=22.0)
        self.zs["session"] = None
        for t in (1300.0, 5000.0, 9000.0):
            self.step(t, away=False)     # bdl_modes owns home/preheat
        self.step(9100.0)                # back to away: claim was dropped
        self.step(9999.0)
        self.assertEqual(self.writes(), [22.0])

    def test_orphaned_shadow_probe_is_reset_but_unknown_22_is_not(self):
        other = self.app.live["zones"]["ski_room"]
        self.at(1000.0)
        self.app._apply(self.other, 22.0, "probe", force=True)
        self.step(1001.0, sp=22.0, zone=self.other)  # probe lost its session
        self.step(1302.0, zone=self.other)
        self.assertEqual(self.writes("climate.ski_room"), [22.0, 12.0])
        self.assertTrue(other["restore"]["force"])
        # a shadow zone at 22 the app never wrote: not ours
        self.kv.clear()
        self.app._last_cmd = None
        other["restore"] = None
        for t in (2000.0, 2400.0, 9000.0):
            self.step(t, sp=22.0 if t == 2000.0 else None, zone=self.other)
        self.assertEqual(self.writes("climate.ski_room"), [22.0, 12.0])

    def test_home_handoff_writes_nothing_and_quiesces(self):
        self.app._tb, self.app._reconcile_pending = {}, False
        self.start_after_stall()
        self.step(1292.0, sp=22.0)
        self.away = False
        self.step(1300.0, away=False)    # home: session ends, no write
        self.assertIsNone(self.zs["session"])
        self.assertIsNone(self.zs["restore"])
        self.assertNotIn("main_floor", self.kv["last_cmd"])
        self.assertTrue(self.app._quiesced())
        self.step(1500.0, sp=21.0, away=False)  # bdl_modes' setpoint
        self.step(1600.0, sp=22.0, away=False)
        self.step(2000.0, away=False)
        self.assertEqual(self.writes(), [22.0])

    def test_start_rechecks_occupancy_at_dispatch(self):
        self.away = False                # preheat began during the stall
        self.clock[0] = 1290.0
        self.app._maybe_start_sessions(True, False, 1000.0)
        self.assertEqual(self.writes(), [])
        self.assertIsNone(self.zs["session"])

    def test_occupancy_change_during_the_journal_save_stops_the_write(self):
        save = self.app._kv_set

        def slow_save(k, v):
            save(k, v)
            self.away = False            # preheat while the save ran
        self.app._kv_set = slow_save
        self.clock[0] = 1290.0
        self.app._maybe_start_sessions(True, False, 1290.0)
        self.assertEqual(self.writes(), [])
        self.assertIsNone(self.zs["session"])
        self.assertNotIn("main_floor", self.kv["last_cmd"])

    def test_retry_rechecks_the_window_after_the_journal_save(self):
        self.start_after_stall()
        self.app.live["window_end"] = 1500.0
        save = self.app._kv_set

        def slow_save(k, v):
            save(k, v)
            self.clock[0] = 1600.0       # the save took past window end
        self.app._kv_set = slow_save
        self.supervise(1420.0)           # retry due, window still open
        self.assertEqual(self.writes(), [22.0])
        self.assertEqual(self.kv["last_cmd"]["main_floor"]["at"], 1290.0)

    def test_retry_respects_window_end_at_the_current_time(self):
        self.start_after_stall()
        self.app.live["window_end"] = 1500.0
        self.supervise(1600.0, now=1400.0)  # stale tick: window over now
        self.assertIsNone(self.zs["session"])
        self.assertEqual(self.zs["stop_reason"], "window end")
        self.assertEqual(self.writes(), [22.0, 12.0])

    def test_probe_is_stamped_at_dispatch_and_retry_respects_its_cap(self):
        self.app.zones = [self.zone]
        self.app.live["window_start"] = 1000.0 + 3600
        self.clock[0] = 1290.0
        self.app._maybe_start_probes(True, False, 1000.0)
        self.assertEqual(self.writes(), [22.0])
        self.assertEqual(self.zs["session"]["start"], 1290.0)
        # still 12, past the grace and the 10 min cap (stale tick `now`)
        self.supervise(1900.0, now=1500.0)
        self.assertIsNone(self.zs["session"])
        self.assertEqual(self.writes(), [22.0, 12.0])

    def restart(self):
        self.app._last_cmd = self.app._unowned_set = None
        self.app._recover_stuck_setpoints()

    def test_restart_restores_only_our_own_22(self):
        self.app._alert = Mock()
        self.kv["last_cmd"] = {"main_floor": {
            "sp": 22.0, "at": 900.0, "owe": True, "last": 12.0}}
        self.ha["main_floor"] = [22.0, 950.0]
        self.restart()
        self.assertEqual(self.writes(), [12.0])
        self.assertIsNotNone(self.zs["restore"])
        self.app._alert.assert_not_called()

    def test_restart_leaves_a_setpoint_changed_while_down(self):
        self.app._alert = Mock()
        self.kv["last_cmd"] = {"main_floor": {
            "sp": 22.0, "at": 900.0, "owe": True, "last": 22.0}}
        self.ha["main_floor"] = [21.5, 950.0]
        self.restart()
        self.assertEqual(self.writes(), [])
        self.assertIsNone(self.zs["restore"])
        self.assertNotIn("main_floor", self.kv["last_cmd"])
        self.app._alert.assert_called_once()

    def test_restart_at_baseline_writes_nothing_but_keeps_the_debt(self):
        self.kv["last_cmd"] = {"main_floor": {
            "sp": 22.0, "at": 900.0, "owe": True, "last": 12.0}}
        self.restart()
        self.assertEqual(self.writes(), [])
        self.assertTrue(self.kv["last_cmd"]["main_floor"]["owe"])

    def test_unknown_22_pushes_once_per_episode(self):
        self.app._alert = Mock()
        self.ha["main_floor"] = [22.0, 950.0]
        self.restart()
        self.restart()
        self.assertEqual(self.writes(), [])
        self.assertEqual([c.kwargs["push"] for c in
                          self.app._alert.call_args_list], [True, False])
        self.app._unowned_set = None
        self.step(2000.0, sp=12.0)       # episode over
        self.ha["main_floor"] = [22.0, 2100.0]
        self.restart()
        self.assertTrue(self.app._alert.call_args.kwargs["push"])

    def test_alert_without_push_only_notifies_ha(self):
        self.app._alert("orphan:x", "msg", push=False)
        self.assertEqual([c[0] for c in self.calls],
                         ["persistent_notification/create"])
        self.app._push.assert_not_called()

    def test_restore_confirm_counts_from_the_dispatch_not_the_save(self):
        self.start_after_stall()
        self.supervise(1292.0, sp=22.0)
        save, stalled = self.app._kv_set, []

        def slow_save(k, v):
            save(k, v)
            if not stalled:
                stalled.append(1)
                self.clock[0] += 65.0    # the journal save stalls
        self.app._kv_set = slow_save
        self.app._end_session("main_floor", "window end", restore=True)
        self.step(self.clock[0] + 1.0, sp=12.0)  # 1 s after the dispatch
        self.assertIsNotNone(self.zs["restore"])
        self.step(self.clock[0] + 60.0)
        self.assertIsNone(self.zs["restore"])

    def test_stale_away_orphan_reset_writes_nothing_in_preheat(self):
        self.app._alert = Mock()
        self.start_after_stall()
        self.step(1292.0, sp=22.0)
        self.zs["session"] = None
        self.step(1300.0)
        self.away = False                # preheat; the tick's view is stale
        self.step(1601.0, away=True)
        self.assertEqual(self.writes(), [22.0])
        self.assertIsNone(self.zs["restore"])
        self.assertNotIn("main_floor", self.kv["last_cmd"])

    def test_terminate_in_preheat_writes_nothing(self):
        self.app._mqtt = None
        self.start_after_stall()
        self.supervise(1292.0, sp=22.0)
        self.away = False                # before the handoff tick ran
        self.app._terminate()
        self.assertEqual(self.writes(), [22.0])
        self.assertIsNone(self.zs["session"])
        self.assertIsNone(self.zs["restore"])
        self.assertNotIn("main_floor", self.kv["last_cmd"])

    def restart_with_restore_owed(self, sp):
        self.app._alert = Mock()
        self.kv["last_cmd"] = {"main_floor": {
            "sp": 12.0, "at": 900.0, "owe": True, "last": 22.0}}
        self.zs["restore"] = {"at": 900.0, "tries": 1, "force": False}
        self.ha["main_floor"] = [sp, 950.0]
        self.restart()
        self.assertEqual(self.writes(), [])
        self.assertIsNotNone(self.zs["restore"])
        self.assertEqual(self.app._active_load(), 2)
        self.app._alert.assert_not_called()

    def test_restart_at_12_keeps_the_restore_and_its_load(self):
        self.restart_with_restore_owed(12.0)
        self.step(1000.0)                # the tick confirms it
        self.assertIsNone(self.zs["restore"])
        self.assertEqual(self.writes(), [])

    def test_restart_unavailable_keeps_the_restore_and_its_load(self):
        self.restart_with_restore_owed(None)
        self.step(1000.0)                # the tick keeps retrying
        self.assertIsNotNone(self.zs["restore"])
        self.assertEqual(self.writes(), [12.0])

    def test_confirmed_restore_watch_ends_at_its_deadline(self):
        self.start_after_stall()
        self.app._end_session("main_floor", "window end", restore=True)
        self.step(1360.0)                # confirmed
        self.ha["main_floor"] = [None, 1400.0]   # then unavailable
        self.step(1290.0 + 1801)
        self.assertFalse(self.kv["last_cmd"]["main_floor"]["owe"])

    def test_backup_never_writes_over_a_person(self):
        self.start_after_stall()
        self.supervise(1292.0, sp=22.0)
        self.at(1400.0, 21.5)            # a person, as the backup starts
        self.app._supervise_zone(self.zone, self.zs,
                                 self.app._climate(self.zone), True, True,
                                 1400.0)
        self.assertEqual(self.zs["stop_reason"], "manual override")
        self.assertEqual(self.writes(), [22.0])
        self.assertNotIn("main_floor", self.kv["last_cmd"])

    def test_terminate_never_overwrites_a_person(self):
        self.app._mqtt = None
        self.start_after_stall()
        self.supervise(1292.0, sp=22.0)
        self.at(1300.0, 21.5)            # set after the last tick, then reload
        self.app._terminate()
        self.assertEqual(self.writes(), [22.0])
        self.assertIsNone(self.zs["restore"])
        self.assertNotIn("main_floor", self.kv["last_cmd"])

    def test_orphan_reset_never_overwrites_a_person(self):
        self.app._alert = Mock()
        self.start_after_stall()
        self.step(1292.0, sp=22.0)
        self.zs["session"] = None
        self.step(1300.0)
        save = self.app._kv_set

        def slow_save(k, v):
            save(k, v)
            self.ha["main_floor"] = [21.5, 1601.0]  # chosen during the save
        self.app._kv_set = slow_save
        self.step(1601.0)
        self.assertEqual(self.writes(), [22.0])
        self.assertIsNone(self.zs["restore"])
        self.assertNotIn("main_floor", self.kv["last_cmd"])

    def test_restart_with_journal_debt_only_reserves_the_load(self):
        self.kv["last_cmd"] = {"main_floor": {
            "sp": 22.0, "at": 900.0, "owe": True, "last": 12.0}}
        self.ha["main_floor"] = [None, 950.0]   # crashed after the 22
        self.restart()
        self.assertEqual(self.writes(), [])
        self.assertIsNotNone(self.zs["restore"])
        self.assertEqual(self.app._active_load(), 2)

    def test_unavailable_with_a_stale_12_never_confirms(self):
        self.start_after_stall()
        self.supervise(1292.0, sp=22.0)
        self.app._end_session("main_floor", "window end", restore=True)
        self.app._climate = lambda z: {"setpoint": 12.0,
                                       "available": False}
        self.step(1400.0)
        self.assertIsNotNone(self.zs["restore"])
        self.assertEqual(self.writes(), [22.0, 12.0, 12.0])  # retried

    def person_during_save(self, sp=21.5):
        save, done = self.app._kv_set, []

        def slow_save(k, v):
            save(k, v)
            if not done:
                done.append(1)
                self.ha["main_floor"] = [sp, self.clock[0]]
        self.app._kv_set = slow_save

    def test_charge_start_never_overwrites_a_person(self):
        self.person_during_save()
        self.clock[0] = 1290.0
        self.app._maybe_start_sessions(True, False, 1290.0)
        self.assertEqual(self.writes(), [])
        self.assertIsNone(self.zs["session"])
        self.assertNotIn("main_floor", self.kv["last_cmd"])

    def test_charge_retry_never_overwrites_a_person(self):
        self.start_after_stall()
        self.person_during_save()
        self.supervise(1420.0)           # retry due; 21.5 set during save
        self.assertEqual(self.writes(), [22.0])
        self.assertIsNone(self.zs["session"])
        self.assertEqual(self.zs["stop_reason"], "manual override")
        self.assertNotIn("main_floor", self.kv["last_cmd"])

    def test_occupancy_is_the_last_check_before_dispatch(self):
        self.start_after_stall()
        self.supervise(1292.0, sp=22.0)
        read = self.app._climate

        def slow_read(z):
            self.away = False            # preheat during the HA read
            return read(z)
        self.app._climate = slow_read
        self.app._end_session("main_floor", "window end", restore=True)
        self.assertEqual(self.writes(), [22.0])
        self.assertIsNone(self.zs["restore"])
        self.assertNotIn("main_floor", self.kv["last_cmd"])

    def test_skipped_start_keeps_the_earlier_restore_debt(self):
        self.app._alert = Mock()
        debt = {"sp": 12.0, "at": 900.0, "owe": True, "seen": True,
                "force": False, "last": 12.0}
        self.kv["last_cmd"] = {"main_floor": dict(debt)}
        self.person_during_save(22.0)    # our delayed 22 lands meanwhile
        self.clock[0] = 1290.0
        self.app._maybe_start_sessions(True, False, 1290.0)
        self.assertEqual(self.writes(), [])
        self.assertEqual(self.kv["last_cmd"]["main_floor"], debt)
        self.step(1300.0)
        self.step(1601.0)                # the orphan reset still sees it
        self.assertEqual(self.writes(), [12.0])

    def test_deadline_is_checked_after_the_setpoint_read(self):
        self.start_after_stall()
        self.app.live["window_end"] = 1500.0
        self.at(1420.0)
        c = self.app._climate(self.zone)
        read = self.app._climate

        def slow_read(z):
            self.clock[0] = 1600.0       # the HA read ran past window end
            return read(z)
        self.app._climate = slow_read
        self.app._supervise(self.zone, self.zs, c, True, False, 1420.0)
        self.assertEqual(self.writes(), [22.0])

    def test_skipped_start_at_a_persons_value_drops_earlier_debt(self):
        self.app._alert = Mock()
        self.kv["last_cmd"] = {"main_floor": {
            "sp": 12.0, "at": 900.0, "owe": True, "seen": True,
            "force": False, "last": 12.0}}
        self.person_during_save(21.5)
        self.clock[0] = 1290.0
        self.app._maybe_start_sessions(True, False, 1290.0)
        self.assertNotIn("main_floor", self.kv["last_cmd"])
        self.step(1300.0, sp=22.0)       # the person then picks 22
        for t in (1700.0, 3000.0):
            self.step(t)
        self.assertEqual(self.writes(), [])

    def test_deadline_is_checked_after_the_occupancy_read(self):
        self.start_after_stall()
        self.app.live["window_end"] = 1500.0
        self.at(1420.0)
        c = self.app._climate(self.zone)

        def slow_away():
            self.clock[0] = 1600.0       # the read ran past window end
            return True
        self.app._is_away = slow_away
        self.app._supervise(self.zone, self.zs, c, True, False, 1420.0)
        self.assertEqual(self.writes(), [22.0])

    def test_callbacks_do_not_overlap(self):
        import threading
        import time as _time
        app = self.app
        app.tick_s = 30
        inside, overlap = [False], []

        def slow_tick():
            inside[0] = True
            _time.sleep(0.3)
            inside[0] = False

        app._tick_inner = slow_tick
        app.live["cycle_id"] = "2026-12-12"

        def bounds():
            overlap.append(inside[0])
            cs = dt.datetime(2026, 12, 12, 9, 0)
            return cs, cs + dt.timedelta(days=1)

        app._cycle_bounds = bounds   # the grade callback's first step
        t = threading.Thread(target=app._tick, args=({},))
        t.start()
        _time.sleep(0.05)
        app._on_grade_time({})
        t.join()
        self.assertEqual(overlap, [False])

    def test_tank_tick_does_not_wait_for_the_zone_lock(self):
        import threading
        import time as _time
        app = self.app
        app._tank_boost = Mock()
        held, release = threading.Event(), threading.Event()

        def hold():
            with app._ctl:
                held.set()
                release.wait(2)
        t = threading.Thread(target=hold)
        t.start()
        held.wait(1)
        t0 = _time.monotonic()
        app._tank_tick({})
        took = _time.monotonic() - t0
        release.set()
        t.join()
        app._tank_boost.assert_called_once()
        self.assertLess(took, 1.0)

    def test_mqtt_connect_leaves_publishing_to_the_tick(self):
        app = self.app
        app.mqtt_base, app.mqtt_avail = "tb", "tb/availability"
        app._disc = Mock()
        app._publish_all = Mock()
        app._mqtt_on_connect(Mock(), None, None, 0)
        app._publish_all.assert_not_called()


if __name__ == "__main__":
    unittest.main()

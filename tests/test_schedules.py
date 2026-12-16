import csv
import datetime as dt
import json
import sqlite3
import tempfile
import unittest
from pathlib import Path

import tb_slab
from tools import schedules as sim
from tools import thermal_inputs as inputs


class DeliveryTests(unittest.TestCase):
    def test_probes_do_not_dilute_sustained_capacity_or_learn_from_future(self):
        probes = [inputs.Delivery(i * 1800, 6, 45) for i in range(30)]
        full = [inputs.Delivery((30 + i) * 1800, 30, 240) for i in range(10)]
        self.assertEqual(inputs.rate(probes + full), inputs.rate(full))
        scores = inputs.capacity_score(probes + full)
        self.assertEqual(scores[0][1:], (195, 40))
        self.assertLess(scores[-1][2], scores[0][2])

    def test_incomplete_water_telemetry_is_not_zero_heat(self):
        db = sqlite3.connect(":memory:")
        self.addCleanup(db.close)
        db.execute("CREATE TABLE samples(ts,zone,calling,supply,ret,away)")
        db.executemany("INSERT INTO samples VALUES(?,'a',1,30,?,1)",
                       [(t, None if t == 120 else 22) for t in range(0, 5400, 60)
                        if not 1800 < t < 3000])
        self.assertEqual(list(inputs.deliveries(db, "a")), [inputs.Delivery(3600, 30, 240)])


class PlantTests(unittest.TestCase):
    def test_energy_weighted_defrost_and_offset_order(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "plant.csv"
            start = dt.datetime(2026, 11, 1, 7, tzinfo=dt.UTC)
            with path.open("w", newline="") as stream:
                writer = csv.writer(stream)
                writer.writerow(["ts", *inputs.CHANNELS])
                for i in reversed(range(1441)):
                    t = start + dt.timedelta(minutes=i)
                    offset = -7 if i < 120 else -8
                    local = t.astimezone(dt.timezone(dt.timedelta(hours=offset)))
                    writer.writerow([local.isoformat(), -2, 1000, 4000, 1,
                                     1 if i % 2 else 3, 0, 3000, 0, 0])
            days = inputs.plant(path)
            self.assertEqual(inputs.curve(days, start.date()), {})
            self.assertAlmostEqual(inputs.cop(inputs.curve(days, dt.date.max), -2), 2)


class ScheduleTests(unittest.TestCase):
    def setUp(self):
        self.weather = [{"Tout": -5, "I": 0, "q": 0}] * 40
        self.cop = [3.6] * 12 + [2.4] * 28
        self.zones = {z: sim.Zone(tb_slab.default_params(), [13, 13.5, 0], 200, 13, 20)
                      for z in sim.LOADS}

    def test_proposal_needs_no_outcome_and_ignores_later_measurements(self):
        db = sqlite3.connect(":memory:")
        self.addCleanup(db.close)
        db.executescript("""
            CREATE TABLE decisions(zone, cycle_id, issued_ts, state, params, target);
            CREATE TABLE samples(ts,zone,calling,supply,ret,away);
            CREATE TABLE forecast_snap(issued_ts,hour_ts,temp,gti);
        """)
        day = dt.date(2026, 10, 20)
        t = int(dt.datetime.combine(day, dt.time(18), dt.UTC).timestamp())
        db.executemany("INSERT INTO decisions VALUES(?,?,?,'[13,14,0]',?,13)",
                       [(z, day.isoformat(), t, json.dumps(tb_slab.default_params()))
                        for z in sim.LOADS])
        db.executemany("INSERT INTO forecast_snap VALUES(?,?,0,0)",
                       [(t, t + i * 3600) for i in range(24)])
        days = {day - dt.timedelta(days=1): {0: (12000, 36000)}}
        first = sim.decision(db, days, day)
        days[day] = {0: (12000, 12000)}
        db.executemany("INSERT INTO samples VALUES(?,'main_floor',1,42,20,1)",
                       [(t + i * 60,) for i in range(60)])
        self.assertEqual(first, sim.decision(db, days, day))
        db.execute("DELETE FROM decisions WHERE zone='ski_room'")
        with self.assertRaisesRegex(ValueError, "aligned"):
            sim.decision(db, days, day)

    def test_no_forced_charge_for_passively_warm_room_even_with_large_cop_spread(self):
        warm = self.zones["ski_room"]
        warm.params["kao"] = 0.001
        warm.state = [14, 15, 0]
        plan = sim.plan(self.zones, self.weather, self.cop, 12, "energy")
        self.assertFalse(plan["ski_room"])
        self.assertTrue(any(plan.values()))
        flat = sim.plan(self.zones, self.weather, [3] * 40, 12, "energy")
        self.assertFalse(any(flat.values()))
        for policy in ("target", "energy"):
            plan = sim.plan(self.zones, self.weather, self.cop, 12, policy)
            for i in range(40):
                load = sum(sim.LOADS[z] for z, block in plan.items() if i in block)
                self.assertLessEqual(load, sim.LIMIT if i < 12 else 0)

    def test_thermostat_recovery_and_storage_accounting(self):
        cold = self.zones["main_floor"]
        cold.state = [11.7, 12, 0]
        result = sim.simulate(cold, self.weather, self.cop, set())
        self.assertIn(0, result.calls)
        self.assertGreater(result.recovery, 0)
        base = sim.Result(100, 100, 1, 12, 3, {15, 16, 17})
        for cost, store, deficit, recovery in [(101, 200, 0, 0), (90, 50, 0, 0),
                                               (90, 100, 2, 0), (90, 100, 0, 3)]:
            candidate = sim.Result(cost, store, deficit, 12, recovery, {2, 3})
            self.assertLessEqual(sim.advantage(candidate, base, self.cop), 0)

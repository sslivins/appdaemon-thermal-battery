"""Offline charging scenarios; never writes setpoints or connects to AppDaemon."""

import argparse
import datetime as dt
import json
import sqlite3
from collections import defaultdict
from dataclasses import dataclass
from pathlib import Path
from statistics import mean
from zoneinfo import ZoneInfo

import tb_slab
from tools import replay, thermal_inputs as inputs


LOADS = {"main_floor": 2, "basement_bunk_rooms": 2, "master_bedroom": 1, "ski_room": 1}
LIMIT = 3
BANDS = (12.1, 12.5)


@dataclass
class Zone:
    params: dict
    state: list
    rate: float
    target: float
    night: int


@dataclass
class Result:
    electrical: float
    store: float
    deficit: float
    low: float
    recovery: int
    calls: set


def simulate(zone, weather, efficiencies, planned, release=12.3):
    """Thermostat recovery has priority and is not blocked by the dispatch limit."""
    p = zone.params
    a, b = tb_slab.discretize(p)
    x = zone.state[:2]
    tube = zone.state[2]
    recovering = False
    calls = set()
    recovery = 0
    electrical = deficit = 0.0
    low = float("inf")
    for i, (step, efficiency) in enumerate(zip(weather, efficiencies, strict=True)):
        if i >= zone.night:
            low = min(low, x[0])
        deficit += max(0, 12 - x[0]) / 2
        recovering = x[0] < (release if recovering else 12)
        heat = 0.0
        if recovering or i in planned:
            calls.add(i)
            recovery += int(i not in planned)
            heat = zone.rate
            electrical += heat / efficiency
        x, tube = tb_slab._step(a, b, x, dict(step, q=heat / 100), p["h"], tube)
    # The model's air/slab capacity ratio is r. Compare terminal stores only
    # within the same zone and initial state; the absolute datum is arbitrary.
    store = 100 * ((x[1] + p["r"] * x[0]) / p["h"] + tube)
    return Result(electrical, store, deficit, low, recovery, calls)


def adjusted(result, baseline, terminal_cop):
    return result.electrical - (result.store - baseline.store) / terminal_cop


def advantage(result, baseline, efficiencies):
    # Do not sell speculative surplus at tomorrow's COP, or borrow from
    # tomorrow by finishing with a depleted slab. Require actual displacement.
    if result.recovery >= baseline.recovery or result.deficit > baseline.deficit:
        return 0.0
    added = result.calls - baseline.calls
    displaced = baseline.calls - result.calls
    # A shorter simulated hysteresis cycle is not evidence of a COP gain.
    if not added or not displaced:
        return 0.0
    if mean(1 / efficiencies[i] for i in added) >= mean(1 / efficiencies[i] for i in displaced):
        return 0.0
    cost = max(result.electrical, adjusted(result, baseline, efficiencies[-1]))
    return baseline.electrical - cost


def candidates(slots):
    yield frozenset()
    for i, start in enumerate(slots):
        for j in range(i, len(slots)):
            if slots[j] != start + j - i:
                break
            yield frozenset(slots[i:j + 1])


def plan(zones, weather, efficiencies, window, policy):
    """One contiguous forced call per zone, in the configured priority order."""
    if policy not in ("none", "target", "energy"):
        raise ValueError(policy)
    loads = [0] * len(weather)
    projected = {band: [0] * len(weather) for band in BANDS}
    schedule = {}
    for name, load in LOADS.items():
        z = zones[name]
        slots = [i for i in range(window) if loads[i] + load <= LIMIT]
        chosen = frozenset()
        if policy == "target":
            # Match the recorded target, without treating later thermostat
            # recovery as useful planned heat.
            best = (float("inf"), 0)
            for block in candidates(slots):
                steps = [dict(r, q=z.rate / 100 if i in block else 0)
                         for i, r in enumerate(weather)]
                low = min(x[0] for x in tb_slab.simulate(z.params, z.state, steps)[z.night:])
                key = (max(0, z.target - low), len(block))
                if key < best:
                    best, chosen = key, block
        elif policy == "energy":
            bases = [simulate(z, weather, efficiencies, chosen, band) for band in BANDS]
            best = 0.0
            for block in candidates(slots):
                if not block or any(not base.recovery for base in bases):
                    continue
                results = [simulate(z, weather, efficiencies, block, band) for band in BANDS]
                if any(projected[band][i] + load > LIMIT
                       for band, r, base in zip(BANDS, results, bases)
                       for i in block | (r.calls - base.calls)):
                    continue
                saving = min(advantage(result, base, efficiencies)
                             for base, result in zip(bases, results))
                if saving > best:
                    chosen, best = block, saving
            for band in BANDS:
                for i in simulate(z, weather, efficiencies, chosen, band).calls:
                    projected[band][i] += load
        schedule[name] = chosen
        for i in chosen:
            loads[i] += load
    return schedule


def check_delivery(db, cases):
    """Hold observed call timing fixed. Is full-rate delivery a good forward model?"""
    rows = {name: {r.start: r for r in inputs.deliveries(db, name)} for name in LOADS}
    for name in LOADS:
        errors = []
        for zones, _, _, future, _ in cases:
            z = zones[name]
            start = future[0]["t"]
            low, logged_rate, added = db.execute(
                "SELECT actual_low,rate,added FROM decisions WHERE zone=? AND issued_ts=?",
                (name, start)).fetchone()
            calls = [rows[name].get(r["t"]) for r in future]
            if sum(c.minutes for c in calls if c) < 30:
                continue
            if added is None or abs(sum(c.heat for c in calls if c) - added) > 0.1 * added:
                continue
            err = []
            for rate in (None, logged_rate, z.rate):
                steps = [dict(r, q=(c.heat if rate is None else rate * c.minutes / 30)
                              / 100 if c else 0) for r, c in zip(future, calls)]
                predicted = tb_slab.simulate(z.params, z.state, steps)
                err.append(abs(min(x[0] for x in predicted[z.night:]) - low))
            errors.append(err)
        print(name, "matched >=30min days", len(errors), "low MAE measured/logged/new",
              [round(mean(v), 3) for v in zip(*errors)])


def decision(db, days, day):
    """Reconstruct a proposal without reading grades, exclusions or post-issue samples."""
    tz = ZoneInfo("America/Vancouver")
    table = inputs.curve(days, day)
    if not table:
        raise ValueError("insufficient prior plant measurements")
    rows = {name: (start, state, params, target) for name, start, state, params, target in
            db.execute("SELECT zone,issued_ts,state,params,target FROM decisions WHERE cycle_id=?",
                       (day.isoformat(),)) if name in LOADS}
    if rows.keys() != LOADS.keys() or len({r[0] for r in rows.values()}) != 1:
        raise ValueError("need aligned first decisions for all live zones")
    start = next(iter(rows.values()))[0]
    local = dt.datetime.fromtimestamp(start, tz)
    if local.date() != day or start % 1800 or not 11 <= local.hour < 19:
        raise ValueError("unexpected decision boundary")
    end = (local + dt.timedelta(days=1)).replace(hour=9, minute=0)
    window = int((local.replace(hour=19, minute=0).timestamp() - start) / 1800)
    night = int((local.replace(hour=22, minute=0).timestamp() - start) / 1800)
    future = replay.forecast(db, start, int(end.timestamp()))
    if not future:
        raise ValueError("missing as-issued forecast")
    zones = {}
    for name, (_, state, params, target) in rows.items():
        rate = inputs.rate(list(inputs.deliveries(db, name, start - 21 * 86400, start)))
        zones[name] = Zone(json.loads(params), json.loads(state), rate, target, night)
    return zones, window, table, future


def proposal(db, days, day):
    zones, window, table, future = decision(db, days, day)
    efficiencies = [inputs.cop(table, r["Tout"]) for r in future]
    local = dt.datetime.fromtimestamp(future[0]["t"], ZoneInfo("America/Vancouver"))
    print("Offline proposal at", local.isoformat())
    for policy in ("target", "energy"):
        blocks = plan(zones, future, efficiencies, window, policy)
        for name, block in blocks.items():
            times = "none"
            if block:
                first = local + dt.timedelta(minutes=30 * min(block))
                last = first + dt.timedelta(minutes=30 * len(block))
                times = f"{first:%H:%M}-{last:%H:%M}"
            print(policy, name, "rate", round(zones[name].rate, 1), times)


def scenarios(db, days):
    tz = ZoneInfo("America/Vancouver")
    grouped = defaultdict(set)
    for name, day, start, state, params, low in db.execute(
            "SELECT zone,cycle_id,issued_ts,state,params,actual_low FROM decisions "
            "WHERE excluded='' AND actual_low IS NOT NULL ORDER BY issued_ts"):
        if name not in LOADS:
            continue
        cycle, _ = replay.load(db, name, (day, start, state, params, low), tz)
        if cycle:
            grouped[cycle.day, start, cycle.end].add(name)
    for (day, start, end), names in grouped.items():
        if names != LOADS.keys() or not inputs.curve(days, day):
            continue
        zones, window, table, future = decision(db, days, day)
        measured = dict(db.execute(
            "SELECT CAST(ts/1800 AS INTEGER),avg(outdoor) FROM samples "
            "WHERE zone='main_floor' AND ts>=? AND ts<? GROUP BY 1 HAVING count(outdoor)>=15",
            (start, end)))
        if any(r["t"] // 1800 not in measured for r in future):
            continue
        observed = [dict(r, Tout=measured[r["t"] // 1800]) for r in future]
        yield zones, window, table, future, observed


def compare(cases):
    totals = defaultdict(list)
    for zones, window, table, future, observed in cases:
        forecast_cop = [inputs.cop(table, r["Tout"]) for r in future]
        actual_cop = [inputs.cop(table, r["Tout"]) for r in observed]
        for policy in ("none", "target", "energy"):
            schedule = plan(zones, future, forecast_cop, window, policy)
            for release in BANDS:
                results = {name: simulate(z, observed, actual_cop, schedule[name], release)
                           for name, z in zones.items()}
                if policy == "none":
                    # Store the reference separately for each thermostat band.
                    for name, result in results.items():
                        totals[release, name, "reference"].append(result)
                overload = sum(sum(LOADS[n] for n, r in results.items() if i in r.calls) > LIMIT
                               for i in range(len(observed)))
                totals[release, policy, "overload"].append(overload / 2)
                for name, r in results.items():
                    base = totals[release, name, "reference"][-1]
                    totals[release, name, policy].append(
                        (len(schedule[name]) / 2, r.recovery / 2, r.deficit,
                         r.electrical, adjusted(r, base, actual_cop[-1])))
    return totals


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("database", type=Path)
    parser.add_argument("plant_csv", type=Path)
    parser.add_argument("--day", type=dt.date.fromisoformat, help="proposal only, YYYY-MM-DD")
    args = parser.parse_args()
    db = sqlite3.connect(args.database.resolve().as_uri() + "?mode=ro", uri=True)
    try:
        days = inputs.plant(args.plant_csv)
        if args.day:
            proposal(db, days, args.day)
            return
        cases = list(scenarios(db, days))
        check_delivery(db, cases)
    finally:
        db.close()
    if not cases:
        parser.error("no complete joint days")
    print("Joint days:", len(cases))
    totals = compare(cases)
    for release in BANDS:
        print("Recovery release", release, "mean forced h, recovery h, C*h below 12, "
              "raw and store-adjusted electrical proxy vs thermostat-only (%)")
        for policy in ("none", "target", "energy"):
            print(policy, "mean hours over dispatch limit:",
                  round(mean(totals[release, policy, "overload"]), 2))
            for name in LOADS:
                values = list(zip(*totals[release, name, policy]))
                base = sum(r.electrical for r in totals[release, name, "reference"])
                print(name, *[round(mean(v), 3) for v in values[:3]],
                      *[round(100 * (sum(v) / base - 1), 1) if base else "n/a"
                        for v in values[3:]])


if __name__ == "__main__":
    main()

"""Offline, walk-forward thermal response comparison. Run as python -m tools.replay."""

import argparse
import datetime as dt
import json
import math
import sqlite3
from collections import Counter, defaultdict
from dataclasses import dataclass
from pathlib import Path
from statistics import mean
from zoneinfo import ZoneInfo

import tb_model
import tb_slab

STEP = tb_slab.STEP
WARMUP = 12


@dataclass
class Cycle:
    day: dt.date
    start: int
    end: int
    night: int
    air: float
    features: list
    observed: list
    slab: list
    coast: list
    called: bool
    minutes: float


def hybrid(air, coast, heated, gains):
    a, b = gains
    return [air + a * (p - air) + b * (h - p)
            for p, h in zip(coast, heated, strict=True)]


def forecast(db, start, end):
    rows = db.execute(
        "SELECT hour_ts,temp,gti FROM forecast_snap WHERE issued_ts="
        "(SELECT max(issued_ts) FROM forecast_snap WHERE issued_ts BETWEEN ? AND ?) "
        "AND hour_ts BETWEEN ? AND ? ORDER BY hour_ts",
        (start - 3600, start, start - 3600, end + 3600)).fetchall()
    if (not rows or rows[0][0] > start or rows[-1][0] < end
            or any(t is None or g is None for _, t, g in rows)
            or any(b[0] - a[0] != 3600 for a, b in zip(rows, rows[1:]))):
        return None
    return tb_slab.build_steps([], rows, start, end)


def trajectory(air, trend, slab_gap, neighbor_gap, recent_heat, weather, schedule):
    """Predict changes from initial air. Schedule is an explicit scenario, not a forecast."""
    rows = []
    cold = sun = dose = pending = 0.0
    for i, (step, q) in enumerate(zip(weather, schedule, strict=True)):
        hours = i / 2
        slow = hours / 24
        fast = 1 - math.exp(-hours / 4)
        rows.append([slow, fast, fast * trend, fast * slab_gap / 3,
                     slow * (13 - air), slow * neighbor_gap, fast * recent_heat / 10,
                     cold / 300, sun / 3, dose / 10])
        cold += (air - step["Tout"]) / 2
        sun += step["I"] / 2
        # Heat reaches room air gradually; a call cannot affect earlier predictions.
        pending += q
        released = pending * (1 - math.exp(-0.5 / 4))
        dose += released
        pending -= released
    return rows


def load(db, zone, row, tz):
    day, start, state, params, logged_low = row
    day = dt.date.fromisoformat(day)
    night = int(dt.datetime.combine(day, dt.time(22), tz).timestamp())
    end = int(dt.datetime.combine(day + dt.timedelta(days=1), dt.time(9), tz).timestamp())
    if start % STEP or not end - 86400 <= start < night:
        return None, "timing"
    weather = forecast(db, start, end)
    if not weather:
        return None, "forecast"
    samples = db.execute(
        "SELECT ts,air,calling,supply,ret,away,outdoor,floor FROM samples "
        "WHERE zone=? AND ts>=? AND ts<? ORDER BY ts",
        (zone, start - 21600, end)).fetchall()
    if any(s[2] is None or (s[2] and None in s[3:5]) or not s[5] for s in samples):
        return None, "telemetry/mode"
    # Sampling cadence changed from ~75 s to 60 s. Bound gaps, not row counts.
    times = [start - 21600] + [s[0] for s in samples if s[1] is not None] + [end]
    if any(b - a > 180 for a, b in zip(times, times[1:])):
        return None, "coverage"
    # Split before integration: even the final historical sample's duration
    # must not depend on the first post-decision timestamp.
    past = tb_slab.build_steps([s for s in samples if s[0] < start], [], start - 21600, start)
    future = [s for s in samples if s[0] >= start]
    actual = tb_slab.build_steps(future, [], start, end)
    if abs(tb_slab.robust_low(actual, night, end) - logged_low) > 0.01:
        return None, "low mismatch"
    neighbor = db.execute(
        "SELECT avg(air) FROM samples WHERE zone='main_floor' AND ts>=? AND ts<? "
        "HAVING count(air)>=18", (start - STEP, start)).fetchone()
    if not neighbor:
        return None, "main floor"
    x, p = json.loads(state), json.loads(params)
    air = past[-1]["T"]
    schedule = [r["q"] for r in actual]
    features = trajectory(air, air - past[0]["T"], x[1] - air,
                          neighbor[0] - air if zone != "main_floor" else 0,
                          sum(r["q"] for r in past), weather, schedule)
    steps = [dict(r, q=q) for r, q in zip(weather, schedule)]
    slab = [a for a, _ in tb_slab.simulate(p, x, steps)]
    coast = [a for a, _ in tb_slab.simulate(p, x, weather)]
    minutes = sum(min(180, b - s[0]) / 60 for s, b in
                  zip(future, [r[0] for r in future[1:]] + [end]) if s[2])
    return Cycle(day, start, end, (night - start) // STEP, air, features,
                 [r["T"] for r in actual], slab, coast, any(s[2] for s in future), minutes), None


def fit(history, heat=True):
    """Ridge with equal weight per cycle; constrain the heat response to be nonnegative."""
    n = len(history[0].features[0]) - (not heat)
    matrix = [[float(i == j) for j in range(n)] for i in range(n)]
    rhs = [0.0] * n
    for cycle in history:
        for row, temp in zip(cycle.features, cycle.observed):
            for i in range(n):
                w = row[i] / len(cycle.features)
                rhs[i] += w * (temp - cycle.air)
                for j in range(n):
                    matrix[i][j] += w * row[j]
    coef = tb_model._solve(matrix, rhs)
    if heat and coef[-1] < 0:
        return fit(history, False)
    return coef if heat else coef + [0.0]


def calibrate(history):
    """Shrink toward the slab model, with separate nonnegative coast and heat gains."""
    aa = bb = ay = by = 1.0
    ab = 0.0
    for c in history:
        w = 1 / len(c.observed)
        for passive, heated, actual in zip(c.coast, c.slab, c.observed):
            a, b, y = passive - c.air, heated - passive, actual - c.air
            aa += w * a * a
            ab += w * a * b
            bb += w * b * b
            ay += w * a * y
            by += w * b * y
    det = aa * bb - ab * ab
    a, b = (ay * bb - by * ab) / det, (by * aa - ay * ab) / det
    candidates = [(0, max(0, by / bb)), (max(0, ay / aa), 0)]
    if min(a, b) >= 0:
        return a, b
    return min(candidates, key=lambda v: aa * v[0]**2 + bb * v[1]**2
               - 2 * (ay * v[0] + by * v[1]))


def evaluate(cycles):
    for i, cycle in enumerate(cycles):
        history = [c for c in cycles[:i] if c.end <= cycle.start]
        if len(history) < WARMUP:
            continue
        models = {"hold": [cycle.air] * len(cycle.observed), "slab": cycle.slab}
        gains = calibrate(history)
        models["hybrid"] = hybrid(cycle.air, cycle.coast, cycle.slab, gains)
        if cycle.called:
            models["slab-off"] = cycle.coast
            models["hybrid-off"] = hybrid(cycle.air, cycle.coast, cycle.coast, gains)
        for name, heat in (("passive", False), ("response", True)):
            coef = fit(history, heat)
            models[name] = [cycle.air + sum(a * b for a, b in zip(coef, row))
                            for row in cycle.features]
            if heat and cycle.called:
                models["resp-off"] = [temp - coef[-1] * row[-1]
                                      for temp, row in zip(models[name], cycle.features)]
        yield cycle, models


def report(zone, cycles, skipped):
    scored = list(evaluate(cycles))
    print(f"{zone}: eligible={len(cycles)+sum(skipped.values())} usable={len(cycles)} "
          f"scored={len(scored)} skipped={dict(skipped)}")
    for called in (False, True):
        group = [(c, m) for c, m in scored if c.called == called]
        if not group:
            continue
        print(f"  {'observed heat' if called else 'no call'} n={len(group)} "
              f"(>=30 min: {sum(c.minutes >= 30 for c, _ in group)}) "
              f"{group[0][0].day}..{group[-1][0].day} (path MAE / night low MAE / low bias, C)")
        for name in group[0][1]:
            path = [mean(abs(a - b) for a, b in zip(m[name], c.observed)) for c, m in group]
            err = [min(m[name][c.night:]) - min(c.observed[c.night:]) for c, m in group]
            print(f"    {name:10} {mean(path):.3f} / {mean(map(abs, err)):.3f} / {mean(err):+.3f}")
        paired = [(c, prev) for c, _ in group for prev in cycles
                  if prev.day == c.day - dt.timedelta(days=1) and prev.end <= c.start]
        if paired:
            error = [abs(min(prev.observed[prev.night:]) - min(c.observed[c.night:]))
                     for c, prev in paired]
            print(f"    prior low (matched n={len(paired)}): {mean(error):.3f}")
    return len(scored)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("database", type=Path)
    args = parser.parse_args()
    tz = ZoneInfo("America/Vancouver")
    db = sqlite3.connect(args.database.resolve().as_uri() + "?mode=ro", uri=True)
    cycles = defaultdict(list)
    skipped = defaultdict(Counter)
    try:
        for zone, *row in db.execute(
                "SELECT zone,cycle_id,issued_ts,state,params,actual_low FROM decisions "
                "WHERE excluded='' AND actual_low IS NOT NULL ORDER BY zone,issued_ts"):
            cycle, reason = load(db, zone, row, tz)
            if reason:
                skipped[zone][reason] += 1
            else:
                cycles[zone].append(cycle)
    finally:
        db.close()
    if not sum(report(z, cycles[z], skipped[z]) for z in sorted(cycles.keys() | skipped.keys())):
        parser.error("no scorable cycles after coverage checks and warm-up")


if __name__ == "__main__":
    main()

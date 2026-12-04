"""Charging-window selection and observed backup availability."""

import statistics

import tb_slab


def backup_duty(events, cooldown_min):
    """Use completed backup-interrupted calls, not budget-complete calls.

    Events are (ts, zone, event, detail), in timestamp order. A restart
    includes the actual backup duration and the existing cooldown.
    """
    starts = {}
    stopped = {}
    ratios = []
    for ts, zone, event, detail in events:
        if event == "session_start":
            previous = stopped.pop(zone, None)
            if previous:
                run, stop = previous
                pause = ts - stop
                if 0 < pause <= (cooldown_min + 30) * 60:
                    ratios.append(run / (run + pause))
            starts[zone] = ts
        elif event == "session_end":
            start = starts.pop(zone, None)
            if start is not None and ts > start and detail.startswith(
                    "backup running"):
                stopped[zone] = (ts - start, ts)
            else:
                stopped.pop(zone, None)
    return statistics.median(ratios) if len(ratios) >= 3 else 1.0


def window_plan(zones, future, start, end, max_load, duty):
    """Reserve whole model steps in priority order, matching live load limits.

    Each zone contains its fitted parameters, state, rate, target and
    maximum charging minutes. Duty reduces expected heat delivery; it
    never changes the live controller's pause/cooldown policy.
    """
    loads = {}
    results = {}
    for z in zones:
        slots = {}
        left_min = z["max_run_min"]
        for r in future:
            t = r["t"]
            if (start <= t < end and left_min > 0
                    and loads.get(t, 0.0) + z["load"] <= max_load):
                fraction = min(1.0, left_min / (
                    duty * tb_slab.STEP / 60.0))
                slots[t] = duty * fraction
                left_min -= duty * fraction * tb_slab.STEP / 60.0
        cap = z["rate"] * sum(slots.values())
        res = tb_slab.required_charge(
            z["params"], z["state"], future, start, end, z["rate"], cap,
            z["target"], z["night_start"], z["cycle_end"], available=slots)
        if res is None:
            return None
        need, low_none, low_with, capped = res
        results[z["name"]] = {
            "need": need, "low_none": low_none, "low_with": low_with,
            "capped": capped, "target": z["target"],
        }
        profile = tb_slab.charge_profile(
            future, start, end, z["rate"], need, slots)
        for r in profile:
            if r["q"] > 0:
                loads[r["t"]] = loads.get(r["t"], 0.0) + z["load"]
    return results


def choose_window(zones, future, temperatures, earliest, latest,
                  min_hours, max_hours, max_load, duty):
    """Shortest feasible window, warmest first; best low if none is feasible."""
    best = None
    for hours in range(min_hours, max_hours + 1):
        candidates = []
        for start in range(earliest, latest - hours * 3600 + 1, 3600):
            temps = [temperatures.get(start + i * 3600)
                     for i in range(hours)]
            if any(t is None for t in temps):
                continue
            candidates.append((sum(temps) / len(temps), start))
        for mean, start in sorted(candidates, key=lambda v: (-v[0], v[1])):
            end = start + hours * 3600
            results = window_plan(zones, future, start, end, max_load, duty)
            if results is None:
                continue
            deficit = sum(max(0.0, r["target"] - r["low_with"])
                          for r in results.values())
            choice = {
                "start": start, "end": end, "mean": mean,
                "hours": hours, "results": results, "deficit": deficit,
            }
            if not any(r["capped"] for r in results.values()):
                return choice
            if best is None or deficit < best["deficit"] - 1e-6:
                best = choice
    return best

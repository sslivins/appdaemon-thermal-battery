# appdaemon-thermal-battery

AppDaemon app that uses a house's **radiant floor slabs as a thermal battery**
while the house is in **away** mode. It charges each zone once a day during the
warmest (highest-COP) afternoon hours, then lets the slab carry the house
overnight. It **learns** how much heat each zone needs from a single morning
check.

> Personal project (Black Diamond Lodge, Sun Peaks), shared as-is.

## How it works

Live zones charge what the **slab model** says they need (see
[Charge decision](#charge-decision-slab-model)): the smallest charge that
keeps the night's low above target, from the room and slab temperature now,
the zone's fitted heat loss and solar gain, and the forecast. The fallback,
when a zone has no usable slab decision, is one learned number per zone,
`k`:

```
budget[zone] = k[zone] x forecast heating-degree-hours (next 24 h, base 15 C)
```

- **Heat is measured, not timed.** Delivered heat is ∫(radiant supply − zone
  return) dt in °C·min. It is counted only while that zone is calling, and
  the first `flush_min` of each call is skipped. Zone pumps are fixed speed,
  so this is proportional to energy and doesn't depend on tank or supply
  temperature.
- **Charging.** The plan picks the warmest `window_hours` block between
  `window_earliest` and `window_latest`. With `window_max_hours` above
  `window_hours`, it tests progressively longer windows and selects the
  shortest one that meets the live zones' slab targets, warmest first.
  If none can meet every target, it picks the window with the smallest
  predicted total shortfall and reports it in `window_capacity`. The
  example config permits five to eight hours inside 11:00–19:00.
  Estimates include the median productive fraction of recent
  backup-interrupted calls and reserve shared zone load in priority order.
  This changes neither backup pauses nor cooldowns. Explicit per-zone
  `max_run_min` limits still apply; otherwise the maximum window is the
  runtime limit. In that block, zones are charged in
  list order (big zones first) while the zones' summed `load` stays within
  `max_load` (large zones are load 2, so two never run together; probes
  follow the same rule, and zones already calling on their own count too).
  A zone
  charges by raising its thermostat to `charge_setpoint`, and is put back to
  `away_setpoint` once its budget is delivered, it hits `max_run_min`
  (optional per zone; defaults to the window length), or the
  window ends.
  - *Occupancy.* Every `charge_setpoint` write (charge, retry or
    probe) checks, in order after the journal save: the zone's setpoint,
    occupancy, then the window/probe limits at a fresh clock (local, no
    I/O, so nothing slow sits between it and the dispatch), so a tick that
    stalled across a switch to home/preheat or past the window doesn't
    start a charge. Every other zone write (`away_setpoint` from a
    restore, retry, orphan reset, backup or terminate) re-reads
    occupancy too: if it isn't away, nothing is written and the zone's
    debt and ownership are dropped. Before that it re-reads the
    setpoint: a `charge_setpoint` write needs the
    zone at `away_setpoint` (or at `charge_setpoint` for a retry), and
    an `away_setpoint` write needs it at either. Anything else is a
    person: nothing is written, ownership is dropped and a running
    session ends as a manual override. A fresh start skipped because the
    zone reads `charge_setpoint` (maybe our own late write) only rolls
    back its own journal entry, so earlier debt stays for the orphan
    reset.
  - *Restore journal.* Kv `last_cmd` records, per zone, the app's last
    setpoint write and whether a restore to `away_setpoint` is owed. It
    is saved before every `charge_setpoint` write (no save, no write).
    A restore is confirmed when the app reads `away_setpoint` at least
    60 s after its restore write was dispatched (AppDaemon clock only),
    with the thermostat available (a stale attribute on an unavailable
    entity doesn't count). Until then
    it keeps its `load` slot and is re-sent every minute, also while
    the thermostat is unavailable; after 30 min it logs a warning but
    keeps the slot. After a confirmed restore the debt is kept until 30
    min after the write (whatever the zone reads then, unless it shows
    `charge_setpoint` and is about to be reset), so a late
    `charge_setpoint` that lands in that time gets an orphan reset. When occupancy leaves away,
    the app writes nothing and drops every debt and session: bdl_modes
    owns the thermostats.
  - *Start check.* The `override_grace_s` (120 s) grace counts from the
    write itself, not the tick's start (a slow tick, e.g. during the
    daily slab refit, can start minutes earlier). If the thermostat still
    reads `away_setpoint` after the grace, the write never landed: it is
    re-sent, and after 3 writes the session ends (restored) with an
    alert. A retry is not sent once the window, runtime or probe limit
    has passed (the session ends normally instead). Any setpoint other
    than `away_setpoint`/`charge_setpoint`, or `away_setpoint` after the
    thermostat showed `charge_setpoint`, is a manual override at once:
    the session ends and the setpoint is left alone. This is checked
    before a backup ends the session, so the backup's restore never
    overwrites a person's setpoint.
  - *Orphan reset.* A live zone (or a forced shadow probe's zone) that
    reads `charge_setpoint` with no
    session or restore running, where the journal says a restore is owed
    and nobody has changed the setpoint since, is put back to
    `away_setpoint` after `orphan_reset_min` (5) and alerts
    (`orphan_reset` event). Only in away mode; a person's setpoint
    (any value the app didn't write, even a later 22) is never touched.
  - *Startup.* After a crash or reload (in away mode), an owed restore
    is re-sent only if the zone reads exactly `charge_setpoint`. Any
    other value means someone changed it while the app was down: the
    debt is dropped with an alert (`changed:<zone>`) and nothing is
    written. At `away_setpoint` or unavailable, nothing is written and
    the debt keeps (or gets) a restore holding its load slot until the
    tick resolves it. A live zone at `charge_setpoint` with no
    journal entry only alerts (`orphan:<zone>`, pushed once per
    episode); it isn't provably the app's.
  - All callbacks that touch zones or the plan (tick, grade, predict,
    weather retry, startup, terminate) run under one lock, so they
    never interleave. The tank has its own lock, so its protective
    restore never waits for a slow zone tick. MQTT reconnects only mark the state for the next
    tick to publish.
  - A tick that takes longer than `tick_s` logs a `slow tick` warning.
- **Tank boost** (`tank_boost`). The radiant supply is the buffer tank, so
  a hotter tank charges faster at a lower COP (about 10% at 35 °C vs 28 °C).
  While a live zone charges and the window-open slab decision said it was
  capped (can't get its full charge), the ECO-600 tank target is raised
  toward `temp`, never more than `max_ahead_c` above the tank so the
  backup's differential can't trip. It is put back to `normal` when no
  capped zone is charging, on home mode, backup, window end, reload, or
  when anything it depends on can't be read. Higher raises go out at most
  once per 5 min; a lower request (the tank fell) and every restore go out
  at once. Events: `tank_target`, `tank_restore`, `tank_unowned_boost`,
  `tank_protect`.
  - *HBX integration dependency.* The HBX service writes the hot-tank MIN
    and then the MAX setting (two calls), and the target entity shows the
    controller's computed target, which could hide a split pair, and the
    state shows a written value optimistically. The app needs
    `hass_hbxcontrols` >= 2.7.0, which puts one poll's unmodified values
    on the target entity: `polled_target`, `hot_tank_min_temp`,
    `hot_tank_max_temp`, and `data_acquired_at` - when that poll's device
    request started, so never later than the cloud read them - plus
    `last_target_write` / `target_write_seq`: per field (`target`, `min`,
    `max`) the integration's last write - its sequence number, when it
    was dispatched (`written_at`, stamped before the request, HA's
    clock), the value, and its outcome (`ok`: true accepted by the cloud,
    false rejected, null in flight) - and a counter of those writes (it
    restarts with HA) - and `polled_relays`: the ECO's stage relays and
    backup (`stage_1`, `stage_2`, `backup`: true/false, null unreadable)
    as that same poll read them. A value
    counts as read back only when all three show it in a current snapshot
    (`data_acquired_at` no older than 2 x `hbx_poll_s`). Boost needs
    all three readable and finite, and the backup off on BOTH sources:
    the backup entity explicitly `off` (unavailable is not off) AND the
    current snapshot's `polled_relays.backup` false (HA publishes the
    entity apart from the snapshot, so it can still read `off` after a
    poll saw the backup on; missing, null or stale = not off).
  - *Stage timing.* The ECO-600 fires the electric backup when its backup
    lag (`lag_entity`, in min, read each time, never written) runs out
    with the 2nd HP stage on and the tank short of target. The lag runs
    from the ECO's call of the second HP (5 of 5 backup starts Nov 28 -
    Dec 4 came 30.0 min after the second HBX relay). The HBX cloud feed
    can't time that: its polls are cloud data, not proof the stage data is
    current. So the stage is timed from the Arctic units' own
    water pumps (`stage_pumps`, hass-macon, local push ~1 Hz): a called
    unit's pump starts within ~30 s of its relay (122 of 124 calls over 10 days), the
    compressor can take 2 min and cycles mid-call, so it isn't used. Both
    pumps on = 2nd stage on. The Macon doesn't expose the ECO's call input
    itself, so `stage_start_delay_min` (5) is taken off the budget for the
    pump following the call.
    - Only observations count: a `state_changed` event (its old and new
      value, at HA's `last_changed`), or a read at startup. AppDaemon 4.5
      stops the app when its HA link fails and re-initializes it once HA's
      states are reloaded. In between (`plugin_stopped`), or while a unit
      link (`stage_links`) is off or a pump isn't on/off, the stage is
      unknown.
    - The start of a both-on spell is the last observation of the
      not-both run before it, a lower bound. A not-both run counts only
      once it has been observed continuously, with valid data, for
      `stage_off_confirm_s` (60): an unknown reading (HA link down, a unit
      link off, a pump neither on nor off, the app restarting) ends the
      run, and an unconfirmed run keeps the previous start - and its
      capped budget - so a short pump blip can't grant a fresh one. At
      startup the run's start is the latest HA `last_changed` of the pumps
      and links (HA kept watching). If the app never saw the stage start
      (first sight is both on, no earlier record), there's no boost until
      it has. The tracking is persisted (kv `tank_boost.s2`).
    - The HBX relays cross-check it and can only move the start earlier.
      They are read only from the target entity's `polled_relays`
      (`stage_relay_keys`, default `stage_1`, `stage_2`), in the same
      state object as that poll's `data_acquired_at`: HA publishes the
      relay binary sensors apart from the target, so a new
      `data_acquired_at` can be out while they still show the previous
      poll. Both on -> start = min(pump start, the acquisition time of
      the last snapshot that showed them not both on - they closed after
      it). A relay 'on' never seen to start (first sight on, or after a
      reload) is never a start of its own; the binary sensors
      (`stage_relays`) only add a further earlier bound while they show
      both on (`last_changed` - two polls). Relays on while the pumps
      aren't for over `stage_mismatch_s` (120), `polled_relays` missing
      or a stage relay unreadable, or an HBX snapshot that isn't current
      -> no boost.
    - *Episode cap.* The earliest start found for a stage-2 episode
      (`cap`, persisted in `tank_boost.s2`) holds through disagreements,
      blips and reloads - each answer can only move it earlier. It is
      released only when the episode is seen to end on both sources:
      the pumps confirmed off (above) AND the HBX relays not both on in
      at least two distinct, current snapshots (different
      `data_acquired_at`, each no older than 2 polls, none further apart
      than 2 polls) whose acquisition times span `stage_off_confirm_s`.
      App ticks re-reading one held snapshot add nothing. A stale or
      unreadable HBX snapshot, or a missed poll, is a gap that restarts
      the relay watch; so does an app restart. This gate holds with no
      cap too: after any start, no boost until two such snapshots show
      the relays not both on. Relays and acquisition time come from one
      read of one entity, so they are always the same poll. HA's
      `last_changed` can date a pump-off run at startup, but can't
      release the cap while the relays say on.
    - Budget: stage on, `start - delay + lag - now`; off, `lag - delay`.
      Boost ends while more than `restore_margin_min` (15) + one tick is
      left, and doesn't start inside that. No boost (and a running one is
      restored) when the stage, its start or the lag (non-numeric, <= 0,
      infinite or not in min) can't be trusted.
  - *Guarantee.* With the app and AppDaemon's HA link running, the first
    restore is sent at least `restore_margin_min` before the earliest
    moment the lag can expire (pump timing, less 5 min for the call), and
    re-sent every 5 min while it doesn't read normal (3 sends within the
    15 min). What the app can't see: hass-macon holding a stale pump state
    without going unavailable (its websocket heartbeat is 45 s), or the
    HBX cloud's delay applying a write. If the app or AppDaemon is down,
    nothing is sent until it starts.
  - *Protective restore.* While a boost is out, each tick checks what the
    ECO reports, not what was asked: a target more than `max_ahead_c` +
    0.5 C above the tank, or - on a poll taken after the optimistic
    display of the last write - MIN != MAX or anything above the last
    value asked (an earlier, higher raise landing late). Any of them
    restores at once, bypassing the raise throttle (`tank_protect`).
  - *Restore.* Every restore sends `normal`, whatever the target reads (a
    raise still in flight may land later). The HBX integration shows a
    written value at once and for max(2 x scan interval, 120 s), then the
    controller's own value, so the debt clears only when a poll *taken*
    `restore_settle_min` (15) after the integration dispatched the last
    write shows target, MIN and MAX at normal. The app notes
    `target_write_seq` just before each write; only `last_target_write`
    records with a higher seq are ours. The debt clears only when all
    three - our last `target`, our last `min` AND our last `max` write
    records - are `ok: true` with the normal value, and the snapshot
    was acquired `restore_settle_min` after the latest of those writes
    (`data_acquired_at` >= `written_at` + settle; both the integration's,
    HA's clock: no comparison between the AppDaemon and HA clocks). A
    rejected, in-flight, missing or foreign record (another value, an
    older seq, HA restarted) never confirms: the restore is re-sent every
    5 min, which records it again. A non-normal read re-sends every 5 min. A debt from a raise
    of ours (`verify: pair`) can only be cleared that way: if the
    integration is rolled back to one without MIN/MAX, the app keeps
    re-sending and alerts, and an operator has to hand it off (runbook).
    Only legacy debts (pre-kv, or found on an old integration) confirm on
    the target alone. The tank path is its own callback, registered first
    at start, and runs before (and apart from) every other check, so a
    failed read or a zone crash can't block it.
  - *Restore debt.* Kv `tank_boost` records the debt (entity, normal value,
    last raise) before every raise, so a crash, reload, config change or
    disabled boost still restores it. At startup, before any other work,
    an owed restore is re-sent. With boost enabled and no debt, a target
    above `normal` with no record of ours is restored and logged
    (`tank_unowned_boost`); until a current poll with target, MIN and MAX
    can be read (target alone on an old integration) that check stays
    pending, boost is blocked and `quiesced` is false. The debt is saved
    before the unowned value is logged; if it can't be saved, the check
    stays pending. `terminate` sends the restore but keeps the debt for
    the next start. A pending restore blocks re-boosting. Once the restore
    has been sent, `quiesced` can be true (so bdl_modes' 15 min handoff
    isn't held up by the settle time), and `tank_restore_settling` stays
    true until the debt clears. Alert (once per
    incident, across reloads): the target still isn't normal
    `restore_alert_min` (10) into a restore, or isn't confirmed 10 min
    after settle; plus the 2 min problem hold (longer within 5 min of
    start). "Recovered" is sent when it's confirmed.
- **Backstop.** Outside charging, thermostats sit at `away_setpoint` (12 °C).
  Any heat they add on their own is recorded as **unplanned**.
- **Grading** happens every morning at `grade_time` and covers the previous
  24 h cycle. Afternoon sun spikes are ignored on purpose.
  - Unplanned (backstop) heat means the zone was under-charged.
  - If there was no backstop heat and the overnight low (`night_start` →
    `grade_time`) was above `target_low + overshoot_deadband_c`, the zone was
    over-charged.
  - The update:
    ```
    needed = delivered + unplanned        (shrunk on overshoot)
    k     += learn_alpha * (needed / actual_HDH - k)   (±max_step_frac/day)
    ```
  - Actual HDH comes from the measured outdoor temperature: the coldest of
    `outdoor_entities`, logged every minute. Sunny hours (Open-Meteo
    shortwave above `outdoor_sunny_sw`, 100 W/m²) use the analysis instead,
    since the probes read up to ~2 °C warm in sun. If fewer than
    `min_outdoor_coverage` (90%) of the hours have readings, it falls back to
    Open-Meteo's analysis. The forecast (`weather.model`, default
    `gem_seamless`) is still what plans; the report compares the 9am forecast
    with the measured values.
  - Sun on the glass is logged too, but not used yet. It is Open-Meteo's
    `global_tilted_irradiance` on a plane facing `weather.window_azimuth`
    (compass, default 202.5° SSW) at `window_tilt` (90 = vertical). This
    accounts for sun angle, day length and cloud. Each cycle stores
    `plan_solar` and `actual_solar` (kWh/m²) for a future
    `budget = k·HDH − s·sun` fit.
  - Learning is skipped on mild days, partial cycles, home mode, or manual
    setpoint changes.
  - If a zone couldn't deliver its budget (it hit max run or the window end),
    the grade reports "capacity-limited" but still learns: `needed` includes
    the backstop heat, so it is the zone's real loss. A `k` budget too big for
    the window marks the zone capped, which turns on the tank boost.
  - **Morning carry.** A backstop call that is running at `grade_time`, or
    starts within `carry_grace_min` (30) after it, is covering the night that
    just ended. The new cycle starts on time (plan and prediction at
    `grade_time`), but the old cycle's grade is held (`grade_held`) and that
    call's heat is booked to the old cycle until it ends. Its night low also
    extends to the end of the call. The grade then runs (`grade_release`) and
    today's budgets are re-sized with the new `k` (`rebudget`) for zones that
    haven't charged yet. The grade is forced after `carry_max_min` (240).
- **Electric backup.** While the backup runs, charging pauses and setpoints are
  restored. Charging resumes after `backup_cooldown_min`. The cooldown counts
  from when the app last saw the backup on, so an HA restart (which resets
  the entity's `last_changed`) doesn't restart it.

`dry_run: true` (the default) never touches a setpoint. It logs what it would
charge, and it still learns `k` from the backstop-only heat, which is a good
way to bootstrap the model.

`live_zones` lists zones that charge for real even while `dry_run` is on,
for a staged rollout (one zone at a time). Everything else stays in shadow.

### Probe runs

With `probe.enabled`, every zone (dry_run zones too) gets one short call
in the `probe.lead_min` before the charging window. The first water back
sat in the loop, so the return dip reads the slab temperature in zones
without floor probes, and the slab model gets a fresh reading before the
window-open decision. The probe has no fixed length: it ends
`after_front_min` after the return rises `FRONT_RISE_C` (2 °C) above its
lowest reading, i.e. once the hot front has come round the loop, so it
adapts to each loop's transit. `max_minutes` is only a safeguard. Zones that
called within `recent_call_min` are skipped (that call already read the
slab). Probe heat is kept separate (`probe_q`): it is neither delivered nor
unplanned, so it doesn't feed `k` learning, and probes don't count toward
`max_run_min`. Events: `probe_start` / `probe_end` / `probe_skip`.

## Shadow predictor (`tb_model.py`)

Logging only; it never changes a budget. At plan time and at
`predict.times` (12:00, 15:00, 18:00), each zone predicts its **no-heat
morning low**: the minimum of the 30-min median air temperatures in the last
`morning_hours` of the cycle. Each zone is fitted by ridge regression on
30-min steps from the last `train_days` days (pure Python, no numpy). Past
steps use the measured outdoor temperature; future steps use the forecast:

```
dT = loss·(Tout−T) + settle·(M−T) + sun·I + sun_mem·S + heat·q + heat_mem·H + d
```

- `I` is sun on the glass; `S` and `H` are slow (6 h) memories of sun and heat.
- `M` is a latent mass temperature, a 24 h average of air temperature.
  Sun lifts the air quickly, but the slab absorbs most of it. After sunset the
  air drops fast back toward `M` and then flattens. The `settle` term
  captures that drop, so it isn't read as loss to outdoors and extrapolated
  all night.

At grade time, each prediction is scored against the actual robust low and
against persistence (last night's low). A prediction counts as valid only if
the zone got no heat after it was issued. The predictor needs
`min_train_days` (3) of samples first. Coefficients are response ratios, not
physical values. Implausible fits (for example a negative loss) are logged
and flagged.

The logged prediction (`pred_low`) can blend in last night's low:
`blend` × the model plus the rest × last night's low. The default is now
1.0 (model only). Last night's low ignores the weather, so it lags whenever a
night is colder or warmer than the one before, and it only scored well in the
whole-°F zones because their readings barely move. The raw model output is
kept in `model_low`.

## Slab model (`tb_slab.py`)

A second shadow predictor (`predict.slab: true`). The slab's stored heat is
the biggest unknown when predicting a zone, so this model tracks it
explicitly. It has two nodes, air `Ta` and slab `Ts`, plus a short "tube"
store that delays heat input by about 1 h (floor sensors peak about an hour
after a call ends). A Kalman filter estimates the slab temperature from:

- air temperature, every 30 min
- floor surface sensors (`floor_entities`), where the zone has them
- the **return-water dip**: in the first minutes of a call, the water that
  sat in the loop comes back at slab temperature before the hot front gets
  round. It is used only if the loop was idle for at least 60 min. It
  matched the floor sensors to within about 0.1–0.35 °C.

Heat input is the integral of (supply − return) while calling (pumps are
fixed speed, so this is proportional to energy). Parameters are fitted per
zone by maximum likelihood with log-normal priors. The fit runs once a day in
a background thread after the 09:00 plan (and at startup if older than 20 h);
it is warm-started and cached in `kv.slab_params`. Each predict time filters
the history and free-runs the forecast with no heat. The predictions table
gets `slab_low` (the predicted low) and `slab_t` (the estimated slab
temperature at issue).

Each heat call is logged in `loop_calls` (and as a `loop_call` event) with:

- the dip temperature
- the time the dip occurred
- the **loop transit time**: call start to the steepest rise of the return,
  when the hot front reaches the return probe

Early transits: main floor 4–5 min, master bedroom 6–6.5 min, basement
master 9.5 min (samples are 1–1.5 min apart).

Set `air_coarse: true` for zones whose thermostat reports whole °F. A zone
with no floor sensor and no heat calls has nothing that observes its slab
(basement bunk so far), so its slab estimate is weakly held near air
temperature, and its old-model prediction is likely the better one.

Backtest, Oct 13–23, hindcast from 18:00 with actual weather (MAE of the
morning low, °C):

| Zone | Old | Slab |
|---|---|---|
| Main floor | 0.53 | 0.20 |
| Master bedroom | 0.92 | 0.37 |
| Basement master | 0.49 | 0.26 |
| Ski room | 0.29 | 0.29 |
| Basement bunk | 0.16 | 0.23 |

With forecasts as issued, forecast error dominates and the two models are
close.

### Charge decision (slab model)

The 09:00 budget (`k` × HDH) only knows the weather: not how warm the room
and slab already are, nor the sun. So when the charge window opens, and
every `slab_replan_min` (30) after that, the slab model decides:

- it filters all data up to now, so heat from earlier in the day is simply
  part of the slab state
- it simulates charging from now at the zone's typical rate (75th
  percentile of past heat per 30 min), with the latest forecast
- it finds the smallest charge (C·min, same units as the budget) that keeps
  the night's low (from `night_start`) at or above `target_low` + the zone's
  margin, capped by the window and `max_run_min`

The margin covers the model's own error: per zone, the `margin.quantile` of
`hind_low - actual_low` (how optimistic it was, below) over the last
`margin.days`, kept in `[0, margin.max_c]` (`margin.default_c` until a zone
has `margin.min_n` scored nights). Overshoot for `k` learning is judged
against the same raised aim.
Nights the model wasn't predicting don't count: home mode, manual
setpoints, overrides during a charge, partial cycles, too few night
samples, or home mode within `margin.home_settle_h` (48 h) before the
decision (the slab state is off for about a day after a home week). The
reason is stored in `decisions.excluded` ('' = counted, NULL = unknown,
not counted). A night is only counted when its cycle was graded and the
app saw away mode (no home sample, and away samples covering at least
`min_sample_coverage` of the span); missing history stays NULL. Each start
classifies any scored rows still NULL in one transaction, after the
tank-target recovery; a failure is logged and doesn't stop the app.
`tools/margin_backtest.py` replays margin variants over the DB.
The default history is seven days so recent errors are not diluted by old,
mild nights. The quantile rounds upward between observed ranks, rather than
selecting a smaller error. This is a bounded error allowance, not a claim
that the physical model's raw prediction is exact.

Heat per sample is weighted by the real time to the next sample. The need
is compared with all loop heat since the decision (`heat` in the zone
state: flush minutes, probes and backstop calls included, as the model
counts them), not with `delivered`, which skips the flush.

The first decision of the day goes to the `decisions` table and a
`slab_decision` event, next to the `k` budget still left; replans log
`slab_replan`. At grade, the first decision's model is re-run from the
stored state with the heat and weather that actually happened (`added`,
`hind_low`), and compared with the actual low. That checks the model's heat
response and feeds the margin.

For `live_zones` the decision drives the charge, up or down: a live zone
charges the slab model's need, zero included (`target` in the zone state;
`session_start` logs `slab` or `k fallback`). A replan can end a charge
early or reopen a zone that stopped. Needs under `min_charge` (20) are
skipped unless the model reports insufficient capacity. A capped zone
continues best-effort charging until a later replan says its target is
achievable and reached, or a backup, runtime, window or other existing
safety condition stops it. A capacity estimate is not a completed heat goal.
The `k` budget is only used when a zone has no slab decision (no
fit, state or forecast), and on slab-controlled days `k` may rise (backstop
heat) but not fall, so the fallback stays sized for real losses. Non-live
zones are logged only.

## Screaming

These conditions raise an HA persistent notification, set
`binary_sensor.thermal_battery_problem`, write ERROR logs, and call any
`notify_services`:

- weather that hasn't updated for `stale_hours`
- stale or unavailable sensors
- an unavailable thermostat
- a failed setpoint restore
- a charge or probe whose setpoint write never showed (sent at once, no auto-clear)
- a zone left at `charge_setpoint` with no charge running, reset to
  `away_setpoint` (sent at once, no auto-clear)
- at startup, a live zone at `charge_setpoint` with no journal entry
  (left alone; pushed once until the zone reads another value, the HA
  notification repeats on each reload)
- at startup, an owed restore whose zone was changed while the app was
  down (debt dropped, nothing written)
- a failed plan
- a crashed tick

They auto-clear on recovery. A condition only alerts once it has lasted
`problem_confirm_s` (default 120 s) and the app has been up for
`startup_grace_s` (default 300 s), so HA restarts and brief sensor blips stay
quiet. `remote_notify` also pushes each problem and recovery to a phone through another HA instance's REST API (here the home HA's `notify.mobile_app_stefan`; its token is `mi_ha_notify_token` in `secrets.yaml`, and adding a new secret needs an AppDaemon restart). To test it, fire the HA event `thermal_battery_test_notify`. Weather problems also set
`binary_sensor.thermal_battery_weather_problem`. The MQTT availability topic
has a last will, so the entities go `unavailable` if the app dies.

### Heating notifications

With `heat_notify: true` (default), `remote_notify` also pushes when any zone
starts or stops calling for heat. The message says whether it's a planned
charge or the backstop, and gives the time, air temperature and measured
outdoor temperature; the stop message adds the run time and the air
temperature change. A change must hold for `heat_notify_debounce_s`
(default 90 s), and the state seen at startup is only a baseline, so
restarts don't send pushes. Each push is also logged as a
`heat_on` / `heat_off` event.

## Entities (MQTT discovery)

- `sensor.thermal_battery_status`: `dry_run` / `idle` / `charging` / `home`.
  Attribute `quiesced` is true once home mode has ended every session and
  dropped every setpoint restore debt (home mode writes nothing; bdl_modes
  owns the thermostats), no boost is running, and any tank restore
  has at least been sent (`tank_reconcile_pending` false). While the tank
  restore waits out its settle time, `tank_restore_settling` (and
  `tank_restore_owed`) are true; the app keeps re-sending normal until
  it's confirmed.
  [bdl_modes](https://github.com/sslivins/appdaemon-bdl-modes) waits for it
  before writing thermostats.
  Attributes include the plan, window, observed `charge_duty`, and the
  per-zone `window_capacity` prediction (including targets and shortfalls).
- `sensor.thermal_battery_<zone>_charge`: delivered heat today. Attributes:
  budget, unplanned, k, session state.
- `sensor.thermal_battery_<zone>_k`: the learned `k`, with long-term stats.
- `binary_sensor.thermal_battery_problem`, `binary_sensor.thermal_battery_weather_problem`

## Data

SQLite `thermal_battery.db` in the app directory has these tables:

- `samples`: 60 s air, floor, setpoint, call, supply and return per zone,
  plus zone blinds open fraction (`covers`), outdoor lux (`lux_entity`),
  measured outdoor temperature (`outdoor_entities`) and away flag
- `weather_hourly`: latest temperature, cloud, sun and wind per hour
  (overwritten as forecasts are replaced by analysis)
- `forecast_snap`: the next 30 h of forecast as issued at each refresh
- `predictions`: shadow predictor output and scores (`model_low`,
  `slab_low`, `slab_t`)
- `decisions`: shadow charge decision at window open and its grade
  (`excluded`: why it's kept out of the margin)
- `loop_calls`: per heat call, the return dip, dip time, loop transit time
  and plateau
- `cycles`: one graded row per zone per day
- `events`
- `k_values`

## Install

```sh
cd ~/docker/appdaemon-base
python3 install_app.py thermal_battery \
    --repo https://github.com/sslivins/appdaemon-thermal-battery \
    --conf ~/docker/appdaemon/conf --restart
```

Requires `requests` and `paho-mqtt` (both present in the AppDaemon image) and
`arctic_mqtt_password` in `secrets.yaml`.

## Morning report

```sh
python3 ~/docker/appdaemon/conf/apps/thermal_battery/tools/report.py --days 3
```

Shows the current plan and charge per zone, graded cycles (morning low, k change and reason), learned `k`, shadow predictions (old model, slab model and last night's low) with MAE, heat calls with the return dip and median loop transit per zone, the last 24 h of events, and problems found in the log.

## Offline thermal replay

From the repository root, run `python -m tools.replay /path/to/thermal_battery.db`
on a consistent SQLite backup with current Vancouver timezone data. The tool
opens the backup read-only. Do not commit the database or reports.

For each zone, the first 12 usable graded cycles warm up the models. Each
subsequent fit uses only cycles complete by that decision. Replay uses the
stored initial state, the latest forecast snapshot at or before the recorded
half-hour boundary (at most one hour old), and six hours of prior telemetry.
It checks the reconstructed 22:00 to 09:00 low against the recorded grade and
reports exclusions. The path metric averages half-hour absolute errors within
each cycle, then averages cycles equally. Positive low bias means too warm.

- `hold` keeps the last air median constant; `slab` replays the recorded
  two-node model. `hybrid` learns separate gains for passive drift and the
  incremental effect of heat, regularized toward the original model.
- `passive` and `response` are separate ridge fits to temperature changes.
  They include the initial main-floor temperature gap as a proxy for coupling,
  not a measurement of heat transfer. Only `response` includes a delayed
  post-decision heat input. `prior low` uses only matched consecutive days.
- On call days the **actual** subsequent heat schedule is a supplied input,
  not a day-ahead prediction. `-off` removes that input without refitting,
  scoring against the same heated observations to test its predictive value.
  These are not measured outcomes of withholding heat. Call days include
  thermostat recovery, so the schedule may itself reveal cold conditions.
  The 30-minute count is cumulative runtime, not necessarily one call.
  The delivery proxy is temperature difference times minutes, not kWh.

Use no-call days to check passive forecasts. Neither group establishes causal
heat response or electrical savings; validate on fresh dates before control use.

### Capacity, COP and offline schedules

```sh
python -m tools.thermal_inputs history.db plant.csv
python -m tools.schedules history.db plant.csv
python -m tools.schedules history.db plant.csv --day 2026-12-15
```

Use a private CSV outside the checkout. Pivot HVAC metrics `temps_raw` by
offset-aware ISO `ts`, one row per timestamp, columns `out_temp` (C) and
`hp1_power,hp1_thermal,hp1_compressor,hp1_mode` plus the same four for `hp2`.
Power is in W, compressor is 0/1 and mode 1 is heating. Leave missing values
blank. Include prior heating days. Do not mix in cooling season.

`thermal_inputs` compares the old positive-bin percentile with the median
of 27+ calling minutes scaled to 30 minutes, shrunk toward the 200 C-minute
fallback. Both use earlier bins within 21 days. Overnight drift is anchored
to the first observed night median; scoring ends before the first call and
requires four more hours. These are coast diagnostics, not day-ahead errors.

COP is gross heating output divided by pump input (including defrost draw,
not heat withdrawn by defrost, circulation or resistance backup). The tool
uses complete intervals up to 120 seconds, days with at least 95% coverage
and 3 C bins with at least 10 kWh of prior input, clamping to the nearest
supported bin. Electricity WAPE uses known thermal output on days with at
least 1 kWh input; it is not a forecast of building demand.

`--day` uses only initial decisions, pre-decision delivery, archived weather
and earlier plant days. It does not require a grade. The comparison uses the
same planner on jointly graded days, replaying the slab model with measured
outdoor temperatures and forecast sun until the next 09:00. The target
benchmark uses recorded targets but not live replans, boosts or interruptions.
The energy policy searches one contiguous block per zone in priority order,
requires a COP advantage over displaced calls, and rejects higher modeled
deficit or costs at either thermostat release assumption. It debits depleted
terminal storage without banking speculative surplus. The report also shows
a symmetric store adjustment for sensitivity.

Only forced calls obey the shared dispatch limit. Thermostat recovery is never
suppressed; the report counts potential overload hours. A step is 30 minutes,
not an emulation of actual thermostat timing. The scenarios share a model,
not independent measured outcomes. They exclude tank dynamics, competing
flow, shadow-zone demand and backup consumption. Compare electrical proxies
within a zone only: flow calibration is missing. Never sum them as house kWh.
These tools do not change the running controller.

### Scheduled shadow observer

CI packages `thermal-shadow.pyz` without AppDaemon, credentials or control code.
Run as an unprivileged user with `umask 077` outside the apps tree. Use a
single-instance lock, e.g. from cron every five minutes:

```sh
flock -n observer.lock python3 thermal-shadow.pyz /path/to/conf/apps ./records
```

Use `--seed` once to include yesterday. The observer opens both SQLite sources
with `mode=ro`, caches prior daily COP bins (75-day lookback), and records the
first proposal per date, not subsequent replans. It marks late reconstructions
retrospective. `status.json` is the heartbeat. After grading, a separate
`YYYY-MM-DD.actual.json` contains the live outcomes and exclusion reasons.
The live outcomes are not measurements of the proposed schedule. Remove only
the observer cron entry to stop it; no controller restart is needed.

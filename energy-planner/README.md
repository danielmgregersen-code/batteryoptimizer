# Energy Planner — Home Assistant add-on

Plans a Growatt hybrid inverter + battery **hour by hour**: when to charge from the grid, when to
store solar instead of selling it, when to discharge, and when to charge the car. It replaces the threshold ladders in the
Node-RED flow (forecast ≥ 10 / 7 / 4 kWh → SoC 10 / 30 / 45 %) with one optimisation over the next
24-48 hours.

It writes the inverter registers and controls the charger and the car while its two HA helpers are
on (see *Production* below). Switching a helper off is the emergency stop: that part then writes
and calls nothing (shown as "Manuel styring" in the panel), so it can be controlled by hand.

## Production

Create two helpers (Settings → Devices & services → Helpers → Toggle):

| Helper | When on |
| --- | --- |
| `input_boolean.energy_planner_produktion` | Every planning cycle (5 min and at each hour) the add-on writes the house-battery registers: battery first (the all-day slot, Enabled/Disabled), charge from grid, max SoC, load-first min SoC and charge rate, and with `export_control` the export limit (0 % when the current hour's sell price is below `export_min_price`, 0.00 kr; otherwise 100 %). While the plan charges the car on sun in the hour (car connected and below its limit), export stays open down to `export_car_min_price` (−0.10 kr), so the car controller sees the real surplus instead of panels throttled to the house load. Remove the export limit from Node-RED when switching over. Only values that differ are written; there is no rate limit. Time slots are never written. |
| `input_boolean.energy_planner_bil_produktion` | Every car cycle (2 min) the add-on carries out the car controller's calls. With `car_control_via: thor` (default) through the THOR alone: charger current, the start and stop buttons and the authorization mode (see "Charging through the THOR" below). With `car_control_via: car`: charger current, the start button and `kia_uvo.start_charge` / `stop_charge` (needs `car_device_id`). The same Kia call is not repeated within 10 minutes while the charger status is unchanged (Kia's cloud quota). |

- **Charging through the THOR** (`car_control_via: thor`, the default; `charger_auth_mode_entity` =
  `select.garage_growatt_thor_ev_charger_authorization_mode`): the car is started, paused and
  resumed on the THOR alone, without Kia's cloud.

  | Step | THOR |
  | --- | --- |
  | start (`preparing`) | start button |
  | pause (`charging`) | stop button: the session ends (`idle`, cable in) |
  | resume after a pause in HA control | switch to plug and charge: the car starts by itself |
  | pause in plug and charge | stop button, then straight back to HA control (`preparing`) |
  | resume from `preparing` | start button |
  | the car paused itself (`suspended_ev`/`evse`) and the plan charges | stop button, then resume as above |
  | nothing to charge while in plug and charge, or the cable pulled | back to HA control |

  So after every pause the THOR is in HA control, and when all charging is done it is in
  `home_assistant_rfid`. The minimum charge time (`car_min_charge_s`) and the cooldown after a pause
  (`car_cooldown_s`, not when the car is below its minimum) still apply, so the charger is not
  restarted every few minutes on the sun. A restart that is not charging within 3 minutes counts as
  failed: in plug and charge it then switches back to HA control (with `car_device_id` or the car's
  switch set, one `kia_uvo.start_charge` is tried after 60 s on the way). After 3 failed restarts in
  6 hours it stops trying and warns "tag stikket ud og ind igen" until the cable is pulled. Each
  step is in the diagnosis trace ("THOR"), and the step in progress is kept in
  `/data/car_thor.json` over restarts. The car's own control below, plug-and-charge restarts and the
  tests are only used with `car_control_via: car`; without the auth mode select it falls back to
  the car.
- **With `car_control_via: car` the car is paused with its charging switch** (`car_charge_switch_entity`,
  `switch.ioniq_9_ev_charging`, turned off) and resumed with `kia_uvo.start_charge`.
  `kia_uvo.stop_charge` makes the IONIQ end the charging session: the THOR registers an unplug 3
  minutes later and cannot start again without re-plugging. The switch only pauses (the THOR stays
  in `suspended_ev`). Leave the option empty to use `kia_uvo.stop_charge` again.
- **SoC between the car's updates:** the Kia integration only reports every 15 minutes. Between
  reports the car's SoC is the last reported one (time from `car_soc_time_entity`,
  `sensor.ioniq_9_last_updated_at`) plus the energy the charger delivered since
  (`charger_power_entity`, sampled every 5 s) × `car_eta`. So the controller stops at the limit or
  target instead of up to ~3 % past it. A full charge (≥ 99 %) still only counts from the car's own
  report. Shown in the Bil tab; `soc_estimated`, `soc_kia`, `soc_kia_at` on the car sensor.
- **Charging losses, measured** (`car_eta_learn`, on): each time the car reports its SoC, the charger
  energy since an earlier report is compared with the SoC rise. Once it has risen at least 8 points
  (the car reports in 0.5 % steps), that segment's efficiency (SoC rise x `car_battery_kwh` / kWh at
  the plug) is kept in `/data/car_eta_segments.json`. With 4 plausible segments (70–99 %), their
  energy-weighted efficiency replaces `car_eta` everywhere: in the plan (kWh at the plug for a
  target), the 100 % decision, and the SoC estimate between the car's reports. The Bil tab shows
  "ladetab 12 % (målt på 6 ladninger)". It measures all the losses between the plug and the battery
  (charger, cable, the car's own consumption while charging) together with any error in
  `car_battery_kwh`, which is what the plan needs.
  **By power:** the loss is larger at a low power (the car's own consumption while it charges is a
  bigger share), so each segment also keeps its charging time and mean power, and once 6 segments span
  at least 1.5 kW the model is stored = η0 x kWh − P0 x hours, i.e. efficiency(P) = η0 − P0 / P
  (least squares). The plan uses the efficiency at full power (it charges from the grid at full power),
  the SoC estimate the one at the power it actually charged with (solar charging at 6 A). The Bil tab
  shows "ladetab 8 % ved 11 kW · 14 % ved 4 kW".
- **A missed departure or extra charge is caught up:** when the departure time (or an extra charge's
  "until") passes while the car is still connected and short of its SoC, the car charges on at once,
  whatever the price, until the car reports the target (100 % on its own report of ≥ 99 %), the cable
  is pulled, or 12 hours have passed. Shown as "Afgangen kl. 07:00 blev ikke nået (96 % af 100 %) –
  lader videre til 100 %". The automatic 100 % charge at rock-bottom prices is never forced and is
  not caught up. The catch-up starts at once: no cooldown after the THOR ended the session and no
  minimum session size.
- **A buffer hour for high targets:** a target at or above `car_high_target_pct` (95 %) - an extra
  charge, a departure or the 100 % charge - is planned to be reached `car_high_target_buffer_h` (1)
  hour before its deadline. The SoC estimate between the car's reports and the losses near the top
  are uncertain, so the last hour is left to catch up (the plan is made again every 5 minutes).
- **No stop on the previous hour's plan:** right after the hour changes, the car controller may run
  before the new plan is made. A charge is then not stopped on the old plan ("Venter på timens nye
  plan"); the new plan is requested at once. (A pause on the THOR shows in the diagnosis trace as
  "add-on'en: pause via THOR'ens stopknap".) At a deadline this is what lets a missed target be
  caught up without a stop and a restart.
- **"Lad nu"** (Bil tab, the extra-charge card): charges at once at full power, whatever the price,
  until the car reports the target SoC in the field (empty: the extra order's target, else the daily
  limit), the cable is pulled or 12 hours have passed. The same catch-up as a missed target; "Stop Lad
  nu" ends it. API: `POST api/car/charge_now` with `{"target": 100}`, `DELETE api/car/charge_now`.
- **100 % only when the car says so:** the SoC estimate between reports stops at 99 % until the car
  itself reports 99 % or more. So a charge to 100 % is not stopped early because the losses were higher
  than assumed. Last night it stopped at 96 %.
- **Full power** (`car_full_power`, on): in an hour where the plan charges the car from the grid, the
  car charges at the highest current the main fuse allows (`car_max_amps`, within `main_fuse_amps` -
  `fuse_margin_amps` on the worst phase) instead of a low current spread over the hour (less charging
  loss). The last hour of a session charges at full power from its start and stops when its energy is
  in; the first hour of a session that goes on starts as late as it can at full power and runs on into
  the next hour, so no extra pause is made.
- **One charge, no pause in between** (`car_one_session`, on; `car_one_session_max_dkk` 5): the THOR
  ends the session about 3 minutes after the car is paused following a longer charge (it registers an
  unplug) and cannot restart it. When the plan splits the car's grid charging into several blocks with
  a pause between them (no sun in the stretch), it is planned again with the car available only in
  the cheapest run of consecutive hours that holds the same energy. That plan is used when it costs
  at most `car_one_session_max_dkk` more and reaches the same targets; the Bil tab shows "samlet i én
  opladning (+1,20 kr)". The only stop left is at the end, when the car is done for the night.
- **Waiting for a plan with the car:** when the car is plugged in (or its SoC becomes known) and the
  current plan has no row for it, the planner plans again at once and the controller waits for it
  (up to 10 min) instead of the no-plan fallback that charged at full power and paused minutes later.
  The critical SoC still charges at once.
- **At least 2 kWh per charge** (`car_min_session_kwh` 2, 0 = off): a planned session (hours with
  car charging, pauses up to `car_pause_gap_hours` included) that brings the car less is taken out of
  the plan, the preview ("Sæt bilen til") and the controller never starts the charger for it (unless
  the car is at its critical SoC). A charge already running may finish.
- **Short gaps are not paused** (`car_pause_gap_hours` 2, `car_pause_min_saving_dkk` 0.20): when the
  plan wants a one-hour pause while charging from the grid, the next planned charge is within the gap
  and waiting saves less than 0.20 kr/kWh, the car keeps charging at `car_min_amps` instead (a pause
  through Kia has been followed by the charger ending the session 3 minutes later). 0 = off.
- **Settings that differ from the defaults** (Bil tab): a card lists every saved option whose value
  differs from the add-on's default, the car's behaviour options first (`settings.CAR_RESET_KEYS`:
  the `car_` options and the plug-and-charge switches, not entities, `car_device_id` or the car's
  facts such as `car_battery_kwh`). "Nulstil bil-indstillinger" sets those back to their defaults
  through Supervisor (`hassio_api`; `POST /addons/self/options` with the whole object, the rest
  unchanged) and restarts the add-on. `GET api/options/changed`, `POST api/options/reset_car`.
- **A new session through plug and charge after "idle"** (`car_control_via: car` only; `charger_restart_with_pnc`, on;
  `charger_auth_mode_entity` = `select.garage_growatt_thor_ev_charger_authorization_mode`): the THOR
  ends the session about 3 minutes after a pause once the car has charged a while, after which it
  cannot be started again. Switching its authorization mode restarts it (about 4 s "unavailable")
  and opens a new session, without re-plugging (the owner's finding, 30 Nov). So "idle" counts as
  "cable in, session ended": the car stays in the plan, and nothing changes until the plan wants to
  charge. Then the add-on switches the mode to plug and charge and starts from the car
  (`kia_uvo.start_charge` after 45 s in "preparing" if it has not started by itself). A pause in
  between goes through the car as usual, and the next block starts from the car again (falling back
  to home_assistant_rfid and a normal start if that does not charge within 3 minutes). When the last
  charge is over (nothing more planned), it stops on the THOR (`charger_stop_button`, the documented
  way out of plug and charge) and switches back to home_assistant_rfid, where the THOR comes back as
  "preparing". So when all charging is done the THOR is always in HA control, and it does not start
  by itself at the next plug-in; unplugging during plug and charge also switches back. At most 3
  attempts in 6 hours; if no charge starts within 3 minutes it switches back and warns "tag stikket
  ud og ind igen". Each step is in the diagnosis trace. The state is kept in
  `/data/car_pnc_restart.json`, so it survives a restart of the add-on.
- **Plug and charge** (`charger_plug_and_charge`, off until tested): with the THOR's "Authorization
  mode" set to plug and charge (on the THOR device in the growatt_thor integration), a start from the
  car opens a new session even after the THOR ended the old one (3 min after a pause), without
  re-plugging. With this option on, the charger's "idle" ("Afsluttet") counts as the cable still in
  and paused by the car: the car stays in the plan, a planned charge restarts it with
  `kia_uvo.start_charge`, and there is no "tag stikket ud" advice (the Bil tab shows "Afsluttet
  (genstartes via bilen)"). Plug and charge also starts as soon as the car asks (plugging in, the
  car's own app): a charge the add-on did not start in the 5 minutes before may be paused at once
  when the plan does not want it, without waiting the minimum charge time. The add-on never changes
  the THOR's authorization mode itself.
- **One-off test: plug and charge after an ended session** (`car_pnc_test`, off): after the night's
  last pause (a charge of 10 min or more, nothing more planned), the add-on watches whether the THOR
  ends the session (up to 6 min). If it does, it sets the THOR's authorization mode to plug and charge
  (the select among the charger's entities with a "plug" option, or `charger_auth_mode_entity`),
  starts from the car (`kia_uvo.start_charge`), stops from the car after 2 minutes, and records the
  statuses for 10 minutes. When the cable is unplugged it sets the mode back to what it was (HA
  control). It runs once; switching `car_pnc_test` off puts the mode back and re-arms it. Results in
  the Bil tab ("Test: Plug and Charge efter afsluttet session"), `GET api/car/pnc_test`,
  `/data/car_pnc_tests.json` and the diagnosis trace.
- **Test: a short restart after a pause** (`car_refresh_test`, off since 0.38.4: tried twice, the THOR
  still ended the session 2:56 after the second, short pause; it ends it about 3:00 after the latest
  pause once the car has charged for a while in the session, however short the last charge). The
  THOR ends the session
  about 3:00 after the car is paused following a long charge (≥ 20 min), while a pause after a 2–5
  minute charge keeps it for hours. So after the add-on paused the car following a charge of at least
  `car_refresh_min_charge_s` (600 s), and the charger really left "charging", it restarts the car
  after `car_refresh_delay_s` (90 s: the Kia start takes up to ~35 s and must land before the 3:00),
  lets it charge `car_refresh_charge_s` (60 s) and pauses it again. The controller's own calls wait
  meanwhile and the car loop runs every 10 s. Then it watches the session for 10 minutes: "holdt" or
  "afsluttet m:ss efter". Results in `/data/car_refresh_tests.json`, the Bil tab ("Test: kort
  genstart efter pause"), `GET api/car/refresh_tests`, and each step in the diagnosis trace.
- **Diagnosis** (Bil tab): from the start of a charge to 10 minutes after it last stopped (a pause
  that resumes within 10 minutes stays in the same trace; at most 24 h; or by hand: "Start diagnose
  nu"), every 5 s the add-on records what changes on the charger's and the car's entities (by
  object-id prefix, plus `car_trace_prefixes`): states and attributes, the charger's heartbeat
  timestamps left out, big JSON attributes (the car's vehicle data) only by the fields that changed
  (e.g. `…ChargingConnector.LockState 2 → 1`). The add-on's own decisions, calls (before they are
  sent) and replies (with the time they took) are written in between, so cause and effect read in
  order. Only the key rows are kept: the add-on's rows, the charger's and the car's status, plug and
  charging states, the connector lock and the car's charging sequence (a night's charge went from
  30 000 rows to under 100); `car_trace_full: true` keeps every change and the starting picture's
  attributes. `/data/car_traces/` (latest 10), `GET api/car/traces`.
- **Turn off the THOR's own automatic charging schedule** (ShinePhone; in HA
  `time.…_automatic_charging_start` / `_stop`, option `charger_schedule_entities`). At the schedule's
  start or stop time the charger ends the running session ("Unknown Stop" on its display), and a
  session paused through Kia cannot be restarted without re-plugging. The panel warns while a
  schedule is set (start ≠ stop), and when the charger ends a session on its own while the plan has
  more for the car.
- If the car cannot be paused through Kia (an error such as a rejected PIN, or the car ignoring the
  stop): no repeated PIN attempts (6 h pause, or switch the car helper off and on), other errors
  back off 2 / 4 / 8 / 15 min, the charger is set to 6 A, and while charging from the grid with
  nothing more planned before the deadline the charger's stop button is pressed as an emergency
  stop (`car_thor_stop_fallback`). The THOR cannot be restarted from the add-on after that: re-plug
  the cable. The warning is shown in the panel and on `sensor.energy_planner_car`.
  The emergency stop needs all of: the pause wanted for at least 5 min, the plan having nothing more
  for the car, and the charger still saying `charging` when read again just before the press. A Kia
  call that returns an error while the charger shows the car paused counts as a success; a call
  with no reply in time counts as unknown ("?" in the log) and is judged by the charger status.
- Write order: what goes off first (charge from grid before battery first), then the limits
  (min/max SoC so that min never exceeds max, charge rate), then what goes on.
- Values are clipped (min SoC ≥ `soc_floor_pct`, max SoC ≥ min SoC, charge rate 10–100) and read
  back; the panel shows "Skrevet"/"Sendt"/"Fejl" per register. A failed planning cycle writes nothing.
- While the battery helper is on, a manual change to a register is overwritten at the next cycle:
  switch the helper off to take over by hand. If the add-on stops, the registers keep the last
  values, which are chosen to stop at the planned state (no grid charging left running).
- The add-on does not touch Node-RED: stop Node-RED's night-charging and SoC branches (and the car
  automation) yourself when you switch the helpers on.
- The services the code can call are limited by an allowlist in `homeassistant.py`: `select` /
  `number` / `button` only on the registers above and the charger's current and start button,
  `kia_uvo.start_charge` / `stop_charge`, and Solcast's dampening services.
- Check once on the inverter that load first with min SoC at (or just above) the SoC does not
  discharge and does not charge from the grid.

## How it decides

Every 5 minutes, just after each full hour (and whenever you press *Kør planlægning nu*) it solves a linear program over the
hours for which both a buy and a sell price exist (today, and tomorrow once the prices are out).
Before tomorrow's prices are published the horizon is extended to `min_horizon_hours` with
**estimated** prices: the last known day's price at the same local hour (shown in italics).

- Minimise `buy × import − sell × export + battery wear`, with leftover battery energy credited at
  the cheapest price in the horizon × the discharge efficiency (what a stored kWh can at least save).
- Battery limits: capacity, max charge/discharge power, SoC floor and ceiling, and separate losses for
  solar → battery, grid → battery and battery → house.
- **Real capacity (state of health)** (`battery_capacity_learn`, on): the BMS reports the SoC as a
  share of the real capacity, so charges and discharges that move the SoC at least 25 points (between
  10 and 95 %) show it: energy / ΔSoC from the 5-minute statistics of `battery_soc_entity` and the
  battery's input / output counters. A charge gives capacity / η (a little high), a discharge
  capacity × η (a little low); the capacity is the geometric mean of the two medians (the latest 30
  of each), so the losses cancel. Runs are kept in `/data/battery_runs.json`. With at least 5 runs
  each way and a result within 70–105 % of `battery_capacity_kwh`, the plan uses it (SoC in kWh, the
  floor and ceiling, the BMS taper). `battery_soh_entity` (the BMS's own SoH in %, if the inverter
  integration has one) wins over the measurement. Shown under the battery's charge curve in the Plan
  tab and as `battery_capacity_kwh` / `battery_soh_pct` on `sensor.energy_planner_mode`.
- The battery only serves the house. It is never sold to the grid (no arbitrage in this version).

Consequences that fall out of the numbers rather than out of rules:

- If selling solar pays more than charging from the grid at night (after losses and wear), the solar
  is sold and the battery is filled at night.
- If selling pays little, the solar is stored for the evening peak.
- A cheap hour before the peak is used for grid charging only if the spread covers the losses and wear.

## The car

Replaces the HA automation *"Solcelle- & Prisstyret ladning: IONIQ 9"* in two layers.

**In the plan** (every planning cycle), while `charger_status_entity` is `preparing`, `charging`,
`suspended_ev`, `suspended_evse` or `finishing`:

- The car is assumed connected until the next `car_deadline_hour` (06:00).
- Below `car_min_start_pct` (38 %; while charging until 42 %) it must reach `car_min_stop_pct`
  (42 %) by the deadline: the cheapest hours before 06:00 are used, the night's prices estimated if
  they are not out yet. Below `car_critical_start_pct` (18 %) it charges straight to
  `car_critical_stop_pct` (22 %). The gap between start and stop keeps it from small top-ups: a car
  at 39 % may stand, one at 37 % is charged to 42 %. The panel shows the minimum as meant, the middle
  of start and stop (40 % / 20 %); the top 2 % is a buffer for the cold and the 12 V battery.
- Beyond that it is charged up to `car_max_soc_pct` (90 %) only from energy that costs less than
  `car_value_dkk_per_kwh` (1.25) at the plug: sun that sells for less, or grid hours that cost less.
  This one number replaces the automation's three price rules (sun if sale ≤ 0.50, full power if
  sale < 0.10, winter grid if buy ≤ 1.25). Note that it is more willing to put sun into the car
  than the 0.50 rule: with one value per kWh, sun selling at 1.05 is cheaper than grid at 1.25.
- The house battery is not used for the car in the plan (`car_from_house_battery: false`).
- **100 % now and then** (`car_full_charge`): only when power is at rock bottom (a negative sell
  price before the deadline, or the night's cheapest hours both among the 5 % cheapest of the last
  30 days and at most `car_full_max_price_dkk`, 0.50 kr/kWh), at most every `car_full_min_days` (14)
  days, never forced however long ago the last full charge was. A night that is only cheap compared
  with dear weeks (1.71 kr) does not count; order an extra charge in the panel for that.
- **Trips**: `input_datetime.ioniq9_afgang` (date and time) and optionally
  `input_number.ioniq9_afgang_soc` (default 100 %). Planned once the departure is inside the horizon.
- **"Hvis bilen sættes til nu"**: while the car is unplugged (and its SoC is known), the plan is also
  solved as if it were plugged in now, without writing anything. The Bil tab shows whether and when
  it would charge, how much and at what grid cost, with the chart; `sensor.energy_planner_car` has
  `preview_kwh`, `preview_window` and `preview_text`. An extra charge can be ordered before plugging
  in and shows in the preview at once.
- **Extra charge** (Bil tab, card "Ekstra ladning"): +10 % or +20 % on top of the car's SoC now, or
  an own target SoC. The target is locked when ordered (it does not creep up while the car charges)
  and is reached by the next deadline, or by the trip if one is set, in the cheapest hours; the
  daily limit is lifted to it (max 100 %). One order at a time; it expires by itself after its
  deadline and survives restarts (`/data/car_extra.json`). API: `POST api/car/extra` with
  `{"pct": 20}` or `{"target": 80}`, `DELETE api/car/extra`.

**The controller** (every `car_interval_seconds`) keeps the automation's mechanics: amps 6-16,
start button from `preparing`, pause/resume (through the THOR, or with `car_control_via: car`
`kia_uvo.start_charge` / `stop_charge`) with
`car_min_charge_s` and `car_cooldown_s`, solar-surplus following with `car_start_surplus_w`,
`car_stop_surplus_w`/`car_buffer_soc` and the house-battery reservation below
`car_house_priority_soc`. What to do comes from the plan for the current hour:

| Situation | Controller |
| --- | --- |
| car ≥ max SoC | pause |
| below critical SoC | charge at max amps |
| plan has grid power for the car this hour | charge at the planned power (≥ 6 A) |
| plan has sun for the car, or the sun sells for less than the car value now | follow the actual surplus |
| no plan available and below the minimum | charge at max amps (fallback) |
| otherwise | pause |

`sensor.energy_planner_car` shows the decision (`charge` / `pause` / `idle` / `none`) with
`target_amps`, `reason` and the service calls it would make. `/api/car` has the log of changes.

## Battery taper and car vs battery

The battery's BMS takes less power in the last part. The add-on learns the charge power per 2 % SoC
bin above 80 % from HA's 5-minute statistics (`battery_charge_power_entity` and `battery_soc_entity`,
about 10 days; 90th percentile, non-increasing, never above `battery_max_power_kw`). Without enough
data it uses the default: full power up to `battery_taper_start_pct` (90 %), then down to
`battery_taper_end_kw` (1 kW) at 100 %. The plan limits the energy stored per hour to what the curve
allows from the SoC at the start of the hour, so it does not count on reaching 100 % faster than
the battery can. The Plan tab shows the curve. For a 4 kW / 7.75 kWh battery it matters little
(it is full within the hour anyway); it matters when the last cheap hour starts high.

Car and battery in the same cheap hours: no fixed priority. The car's minimum by the deadline comes
first (a near-hard target), the main fuse shares the grid, and beyond that the cheapest overall
result wins (the battery when tomorrow's peak saves more than the car's 1.25 kr/kWh). The plan's
tooltip and the "Nu" tile say how an hour is split and why.

## Garage heat pump

`climate.varmepumpe` (`heat_pump_entity`) gets its setpoint from the price: the garage is a heat
store, so in the cheapest third of the next 24 hours the setpoint goes up by `heat_pump_band` (2 °C),
in the dearest third down by it, otherwise it stays at `heat_pump_setpoint` (12 °C, the garage then
measures about 14 °C). Hours where the plan curtails sun or exports at a sell price <= 0 count as
cheap. Safety from the garage sensors (`heat_pump_temp_entity`, `heat_pump_humidity_entity`): never
lower below `heat_pump_room_min` (11 °C, warm up below 10 °C), never raise above `heat_pump_room_max`
(17 °C), never lower at humidity above `heat_pump_humidity_max` (70 %) or without a reading. The
compressor regulates by itself; the mode (heat/off) is never touched. Written with
`climate.set_temperature` at most once per hour while the helper
`input_boolean.energy_planner_varmepumpe_produktion` is on (create it; off = manual control). The
The load forecast follows the control: every hour the level the heat pump ran with is logged
(`/data/heat_pump_levels.json`), its mean use per level is learned from its meter
(`heat_pump_power_entity`, recent days weighted most), and from two hours ahead the next 24 hours use
that value for the hour's level instead of the heat pump's clock-hour profile (until a level has 3
hours of data, the profile stays). The
Plan tab shows the setpoint, why, the garage's temperature and humidity and the next 24 hours;
`sensor.energy_planner_heat_pump` has the same for dashboards.

## Main fuse

The car (16 A = 11 kW over three phases) and grid charging of the house battery (4 kW ≈ 6 A per
phase) on top of the house load can come close to a 25 A main fuse.

- **The plan** keeps the worst phase below `main_fuse_amps` − `fuse_margin_amps` (25 − 3 = 22 A)
  in every hour. Car and battery are three-phase. The house load is spread over the three phases
  plus its measured skew: how far the worst phase is above the mean of the three (car, battery and
  inverter are even, so this is the house's own). The current hour uses the skew measured now, the
  hours after the 95th percentile of the last 7 days (`/data/phase_unbalance.json`, a sample at each
  reading of the phases). Only when the measurements fail now, or there are fewer than 30 samples,
  is the house load counted as if it were all on one phase (the worst case). The plan's `fuse` shows
  `mode` (measured / worst_case), `unbalance_now` and `unbalance_ahead`. The LP decides which of the two gets less. Example: car 16 A + house
  0.8 kW (3.5 A) leaves about 2.5 A, i.e. ~1.7 kW, for the battery.
- **The live guard** uses the grid current per phase, from the grid power per phase and the grid
  voltage: `grid_power_entities` (`sensor.growatt_ac_power_to_grid_l1..3`, what is actually drawn
  from or sent to the grid; the sign is ignored, kW converted) divided by the phase voltage from
  `grid_voltage_entities` (`sensor.growatt_grid_voltage_l1..3`; a value above 300 V is measured
  between two phases and divided by √3, about 400 V → 230 V). Example: 5.5 kW on L1 at 398 V is 24 A.
  If one of those is unavailable, the current sensors (`grid_current_entities`) are used. On the
  Growatt those are the inverter's own currents and read too low, so the car and the dryer behind
  it are not seen. When the
  highest phase would exceed the fuse − 1 A, the car controller lowers the car's amps (not below 6 A;
  the reason says "begrænset af hovedsikringen"). If the car is at 6 A or not charging, the battery
  check every minute lowers the grid charge rate (production only) and gives it back in 10 % steps
  once there is 3 A of room. Without the sensors, only the plan's limit applies, and the panel
  shows a warning.
- The Plan tab shows the highest phase against the fuse.

## The panel

Opens from the sidebar (*Energy Planner*), through ingress.

- **Plan**: what the planner would do now and over the horizon. Chart: prices (estimated hours
  hatched), energy per hour (charging above the line, discharging and export below, the mode as a
  strip on top, the car's ~11 kWh bars cut with a break mark so the house flows stay readable) and
  the SoC of the house battery and the car. Hover or use the arrow keys for every value of an hour.
  "Planner mod inverteren nu" shows each register the planner would set next to its current value.
- **Bil**: the car controller's decision and the calls it would make, the car plan, and its log.
- **Sol**: the solar forecast for today and the coming two days (p10–p90 band with the correction,
  Solcast's p50 dashed, what the plan uses, today's actual production as bars); forecast against
  actual day by day (today, yesterday and the 12 days before): actual, Solcast p10/p50/p90, Solcast
  with the current correction, and the forecast from the evening before (what the plan counted on
  at 20:00 the day before, kept in `/data/pv_dayahead.json` from 0.9.0 on), with a table of daily
  totals; and the shading correction (moved here from the Plan tab).
- **Økonomi**: what the installation cost and earned, from HA's long-term statistics (so with history
  from before the add-on): today / 7 / 30 / 90 days / 1 year. System value (what the panels and
  battery saved compared with buying everything), split into the sun's and the battery's part;
  net cost, bought and sold for; the car at the buy price; self-sufficiency. Charts per hour (up to
  7 days) or day: system value (sun + battery, the battery negative when it charges from the grid),
  money in and out, cumulative value, energy; and a table per day. Formulas in `app/economy.py`.
- **Evaluering**: what actually happened over 7/14/30 days. Daily grid cost, price paid per kWh,
  how often the planner agreed with Node-RED (a strip of both over time), solar actual vs. forecast
  with the least-squares best `pv_p10_weight`, consumption actual vs. forecast.

To work on the panel without Home Assistant: `python tools/dev_server.py` and open
`http://127.0.0.1:8010/` (real 2026-11-14 prices and forecast, a connected car, 14 days of
synthetic log).

## Inputs

| What | Source (default entity) |
| --- | --- |
| Buy / sell price per hour | Strømligning: `sensor.stromligning_current_price_vat`, `sensor.stromligning_production_price_vat` (`prices`); forecast `sensor.stromligning_forecasts_vat`; fallback `sensor.kob_af_el`, `sensor.salg_af_el` (`raw_today`, `raw_tomorrow`) — see *Prices* below |
| Solar forecast per hour | Solcast `detailedHourly` of `…forecast_today`, `_tomorrow`, `_day_3` — p50 blended with p10 (`pv_p10_weight`) |
| Battery SoC | `sensor.growatt_battery_soc` |
| Base load | Hourly means of `sensor.growatt_total_house_load` **minus** EV charging (`car_power_entity`, default `sensor.ioniq_9_ladeeffekt`; hours without its statistics and above `car_detect_kw` are left out as car charging) (and minus grid charging of the battery if the sensor includes it), per (weekday/weekend, hour) over `profile_days` (56), recent days weighted most (half-life `profile_half_life_days`, 10) plus the same weeks last year (`profile_last_year_weight`, 0.5). Appliances with their own meters (`load_submeters`) get a plain mean each, the rest a trimmed mean; appliances that run when needed have their timing smoothed (weekday and weekend pooled, ±`load_submeters_smooth_hours` = 2 h, the day's energy kept), while `load_submeters_steady` (the heat pump) keep their hourly profile; in the current hour the meters' live power replaces their profile (next hour: half) |

### Prices

Settlement is per hour, so quarter-hour prices are always averaged to the hour. Every hour of the
plan gets its price from the first of:

1. the price sensors (`price_buy_entity`, `price_sell_entity`, Strømligning),
2. the fallback sensors (`price_buy_fallback_entity`, `price_sell_fallback_entity`, the old Energi
   Data Service templates) for hours the price sensors lack,
3. Strømligning's forecast (`price_buy_forecast_entity`), remembered per hour (the sensor starts two
   days ahead, so tomorrow's forecast is the one it showed yesterday; kept in `/data`, and read back
   from HA's history at start); the sell price of a forecast hour is the
   forecast minus the buy - sell difference at the same hour of the last known day,
4. the same hour of the last known day.

3 and 4 are "estimated" (italic in the plan table, the source in the tooltip), and only fill up to
`min_horizon_hours`. Known prices are never replaced by a forecast.

The economy and the 30-day price history (the 100 % rule) also take each hour from the price sensor
and else from the fallback. Strømligning's buy sensor has `state_class: total`, so HA keeps its
hourly `state` rather than a `mean`; both are read. Once Strømligning has a month or so of history
(the Økonomi tab's longest period you use), clear the two fallback options; nothing else changes.

Until statistics are available (or if the query fails) it plans with `default_load_kw` and says so in
the UI.

If `car_power_entity` has no long-term statistics for an hour, the car cannot be subtracted; such
hours with more than `car_detect_kw` (4 kW) of load are taken to be car charging and left out, so the
car's night charging does not become 3-4 kW of base load.

On the SPH10000TL3 the house load does not include the battery's charging, so
`load_includes_battery_charging` defaults to `no`. For integrations that do count it, `auto` checks
the statistics (only when the car's statistics exist): at night (no sun, car not charging) it compares the base load in hours where the
battery charges with hours where it is idle. If the difference is more than half the charging
power, the grid part of the charging (`battery charge - solar`) is subtracted from the profile.
`load_includes_battery_charging` (`auto` / `yes` / `no`) overrides it. The Plan tab's
"Forbrugsprofil" card shows the profile and what was found.

## Solar correction (trees and other shading)

Solcast does not know about the trees. The add-on learns, per hour of the day, how much of the
forecast actually arrives, from Solcast's forecast (recorded every cycle in `/data/pv_history.json`)
and the actual production (`pv_power_entity` statistics), over the last `pv_dampening_days` (60).
Clear days are rare, so the window is long, but recent weeks count most: an hour `age` days old
weighs `0.5^(age / pv_dampening_half_life_days)` (7) in the fit, so the sun's changing path and
growing trees are followed. When the sun moves behind (or out from) the trees, waiting for weeks of
history is too slow, and it is the clear days that show it: an hour with at least 2 clear days
(clearness ≥ 0.6) in the last 10 days takes its shade from its latest 2 clear days alone
(`pv_dampening_recent_clear`, on). Cloudy days say little about shade and do not dilute it. Other
hours use the weighted history. The model's `source` per hour says which (`recent` / `history`). Each past hour is measured against the clear sky of its own weeks
(the highest p90 within ±10 days of it). Solcast only keeps 14 days of history, so the longer
window fills up from the add-on's own recordings (kept for 180 days).
At start it also fetches Solcast's own 14 days of undampened forecast history
(`solcast_solar.query_forecast_data`), so it can learn right away; its own recordings take precedence.

Shading only takes the direct sun, so the correction depends on the clouds:

    factor = 1 - shade[hour] x clearness        clearness = Solcast p50 / clear-sky p50 for that hour

On a clear day a shaded hour gets the full correction; on an overcast day almost none. The clear-sky
reference is the highest p90 Solcast gave for that hour in the last three weeks, so Solcast's own
forecast serves as the cloud forecast (no weather integration needed). `shade` is fitted by least
squares, which weights the clear hours most. Hours with the export limit at 0 (panels throttled) and
hours at the inverter's limit are left out.

- `pv_dampening`: `auto` (learn, plus the manual hours), `manual` (only the manual hours) or `off`.
- `pv_dampening_manual`: fixed clear-sky factors, e.g. `14:0.3, 15:0.2`.
- `solcast_push: true` also sets the factors in the Solcast integration (`solcast_solar.set_dampening`)
  once a day, or sooner if they move a lot, so HA's own Solcast sensors match. Solcast only takes one
  factor per hour, so it gets today's (from today's clearness); the planner itself corrects every
  hour of the horizon with its own clearness. The add-on knows what it has set and learns against
  the undampened forecast, so nothing is dampened twice.
- If Solcast's own *automated dampening* is enabled, the add-on uses Solcast's corrected forecast
  and pauses its own correction (the two cannot both set the dampening).

The Plan tab's "Solkorrektion" card shows Solcast, actual and corrected per hour, the factors, and
what is set in Solcast.

## Dashboard

`dashboards/solceller.yaml` is a ready-made Solceller view (sections layout, needs apexcharts-card):
the planner's status and next action, live tiles, solar today vs. forecast, price / planned energy /
planned SoC for the next 30 hours, cost today, "Kommende", the planner vs. register table, the car,
and the register controls. It is one view: paste it in *Edit view → ⋮ → Edit in YAML* (not the raw
configuration editor, which expects a whole dashboard). `dashboards/solceller-dashboard.yaml` is the
same as a complete dashboard for the raw configuration editor of a new dashboard. Solcast `detailedHourly` values are average kW over the hour, i.e. kWh per hour.

## Front page

Two ready-made card stacks for the Home Assistant front page: `dashboards/forside-tile.yaml` (HA's
own tile cards) and `dashboards/forside-mushroom.yaml` (Mushroom from HACS), one card per line. Paste one via Edit
dashboard → Add card → Manual. They show:

- **Sæt bilen til?** `sensor.energy_planner_car_advice`: `plug_in` (would charge if plugged in now,
  with when, how much and the cost), `not_needed`, or while connected `charging` / `waiting` /
  `full`; attributes `title`, `text`, `icon`, `color`.
- **Elpris nu** `sensor.energy_planner_price`: the hour's buy price, `level_da`
  (billig/normal/dyr, the cheapest/dearest third of the next 24 h) and `cheapest_text` (the cheapest
  3 consecutive hours, e.g. "billigst i nat kl. 02–05 · 1,12 kr") for washing and drying.
- **Husbatteri** `sensor.energy_planner_mode`: `title` ("Lader fra nettet · 41 %") and
  `next_action`.
- **I dag** `sensor.energy_planner_savings_today`: the installation's value today, as "Anlægsværdi"
  in the Økonomi tab (consumption at the buy price minus the net cost), so far (the counters, whole
  hours) and `expected_dkk` for the whole day (plus the plan's hours to midnight, the current hour in
  full). Once tomorrow's real prices are out (about 13:00) the whole of tomorrow is in the plan, and
  `tomorrow_dkk` / `tomorrow_solar_kwh` (`tomorrow_known`) give its expected value from the plan's
  hours; the text then ends with "i morgen forventet +45 kr", and the Økonomi tab's "Resultater" shows
  tomorrow as "(forventet)" and today's expected total next to "indtil nu". `lines` / `text_lines`
  hold the same as three lines for the Mushroom front card ("Sol +14 kr · batteri −2 kr · forventet
  +20 kr i alt" / "Sol 9,2 af 18,4 kWh" / "I morgen forventet +45 kr").
  `title` "Anlægget: +12 kr i dag", `text` "sol +14 kr · batteri −2 kr · forventet +20 kr i alt
  · sol 9,2 af 18,4 kWh": sun stored instead of sold is a lost sale in the battery's part, matched by
  the sun's part until it is used. `solar_value_dkk` / `battery_value_dkk` are attributes.
- **Maskiner** `sensor.energy_planner_appliances`: the best start of each appliance in the next 24
  hours (`title` "Opvask i nat kl. 03 · Vask nu · Tørretumbler kl. 13", `text` one line each with the
  cost and the saving against starting now, `appliances` the details). See *Appliances* below.
- **Advarsler** `sensor.energy_planner_warnings` (number of messages, `messages`): shown only when
  something needs attention (car/Kia problems, manual control, planning errors, missing entities,
  the THOR's own schedule). The configured entities are checked every planning cycle, so a missing
  entity shows within minutes and its warning goes away as soon as it is back.

## Lifetime value and payback (Økonomi tab)

Day by day from `installation_date` (2023-07-01) the best source is used: the add-on's own measured
value ("Anlægsværdi", days with at least 22 hours of counters and prices), else the daily change of
the older value sensor `lifetime_value_entity` (`sensor.power_sum_vaerdi_af_anlaeg_kr`, from 25 Oct
2023), else an estimate: the day's solar production (`solar_counter`) x the value per produced kWh of
the same calendar month, learned only from days before `lifetime_price_change` (2026-01-01, when the
electricity tax was cut), so the early months are priced at the old tax level.

Expected per year: the last 365 days; once there are 90 days after the tax change, only those, scaled
to a year by the months' share of the solar production. Payback: `installation_cost_dkk` (120 000)
minus the total, at the expected rate (or the day the total passed the cost). Expected over
`installation_life_years` (25): the total plus the yearly forecast for the years left.
Goals: `installation_cost_dkk` (120 000) paid back in `goal_payback_years` (10), i.e. 12 000 kr a year,
spread over the calendar months by what they have earned historically (the mean value per day of each
month over the measured / old-sensor days, so spring - sun and high prices - weighs most; a year adds
up to 12 000 kr). Days that are clearly errors in a source (further than 8 robust deviations from the
median, e.g. a counter reset) are left out and the next source is used; they are listed on the card. The card shows today / this week / this month / this year against the
goal so far, "Overblik mål" (the total so far and the forecast, dashed, against the price), the week's
days against their goal (‹ › to page back), a results table per day for a chosen month (green from
100 %, orange from 75 %, red below) and "År status" per month.
`GET api/lifetime` (cached 6 h, `?refresh=true`).

## Appliances

`appliances` lists the meters: `Opvask=sensor.shelly_opvaskemaskine_power,Vask+Tørretumbler=sensor.bryggers_shelly_vask_og_torre_effekt`.
A meter with two names serves a washing machine (first) and a heat pump dryer (second), split every
5 minutes so the two always add up to the meter, also while both run (`appliances.split_series`).
The model follows the measured meter (17–27 Nov 2026, `tests/fixtures/laundry_5min.json`):

- the washer: a 1–2 kW heating spike for 5–20 minutes, then a very steady 45–90 W for 2–3 hours and
  a 200–450 W spin at the end (0.13–0.97 kWh);
- the heat pump dryer: 350–850 W, swinging 350 <-> 550 W every 5–10 minutes, rising over its first
  half hour, hardly ever under 200 W, for 1–4.5 hours (0.5–2.2 kWh).

The dryer runs where the 15-minute median stays at 200 W or more for at least 30 minutes, with at least
30 minutes inside 200 W–`appliance_dryer_max_w` (1500); outside, everything is the washer.
`appliance_dryer_min_w` is no longer used (a value set for the earlier steady-floor model hid the
dryer). Inside a drying, a washer is there when its heating spike stands 600 W above the dryer's own
level, or a wash that had not yet spun was running just before; its share is its learned programme's
curve placed at the spike (the spike itself is what stands above the dryer), or without programmes the
spike plus 70 W until the wash ends (its tail after the drying) or the drying does. The dryer is the
rest. On the real meter this finds all 8 washes, all 5 dryings, and splits the one run with both (26
Nov 15:12, 2.30 kWh) into 1.74 kWh drying and 0.55 kWh wash.

**The washer's programmes:** runs without the dryer are washes on their own and are kept
(`_wash_only:<meter>` in `/data/appliance_runs.json`, the latest 30, with their 5-minute powers).
They are grouped by length (within 30 min / 20 %) and the heating at their start (kWh above 150 W in
the first 30 minutes, within 0.1 kWh / 40 %; steadier than the highest 5-minute mean); a group seen at
least twice is a programme, its median curve scaled to the washes' median energy. Names: the shortest
under an hour "Sport", heating of 0.4 kWh or more "60° eco" (measured 0.55 vs 0.07–0.2), others "20°"
(a single programme without Sport is just "Vask"). Under the dryer the programme whose spike and
length fit best is used. **On the card** the washing machine is one "Vask" row: its programmes
averaged hour by hour, weighted by how often each is used; the dryer's row uses its own measured runs,
learned from its first one, its hourly profile the mean of the runs still running in each hour.
Runs learned before 0.37.0 for a shared meter are dropped once and learned again.

Runs are found in the meters' 5-minute statistics once an hour (power above 15 W, pauses up to 15 min
inside a run, at least 0.1 kWh) and kept in `/data/appliance_runs.json` (the latest 20 each). From 3
runs the program is learned: median length and energy, and the share of the energy per hour from the
start. Before that: dishwasher 2.5 h / 1.0 kWh, washer 2 h / 0.8 kWh, dryer 2 h / 2.0 kWh.

The cost of a start uses the plan: per hour, sun the plan would curtail is free, sun it would sell
costs the sell price, the rest the buy price. The best start is the cheapest whole hour (or now) from
which the program ends within the next 24 hours; "nu" when waiting saves less than 0.25 kr.

## Heat pump off in the dearest hours

A dear hour without sun to sell is "off" when it is one of the `heat_pump_off_hours` (4) dearest of
the next 24 hours, or its price is at least the `heat_pump_off_percentile` (90) of the last 30 days'
prices - so a dear day can switch it off for longer. Then the add-on calls `climate.set_hvac_mode`
`off` and remembers the mode it had; when the hour is no longer "off" it switches it on again with
that mode (a heat pump switched off by someone else is left alone). Below `heat_pump_off_min_temp`
(10 °C in the garage) it runs whatever the price, until the garage is a degree warmer; too humid or no
temperature reading: no switching off.

**Hard price limit** (`heat_pump_max_price_dkk`, 4.00 kr/kWh; 0 = none): in an hour whose buy price is
at or above it the heat pump is off whatever else, also below `heat_pump_off_min_temp`, with high
humidity, without a temperature reading or with free sun. When the price falls below the limit it is
switched on again (and runs if the garage is under its minimum). The 24-hour plan and the load
forecast count those hours as off.

## Outputs

Non-persistent sensors, rewritten every cycle:

| Entity | Meaning |
| --- | --- |
| `sensor.energy_planner_mode` | `grid_charge`, `solar_charge`, `discharge` or `hold` for the current hour. Attributes: all setpoints, saving vs. solar-only, and in Danish `label`, `detail`, `summary`, `next_action`, `next_change`, `upcoming` (list of `label` / `when` / `text`) |
| `sensor.energy_planner_soc_target` | Battery-first max SoC: charging target, or the current SoC in `hold`; `unknown` while discharging |
| `sensor.energy_planner_soc_floor` | Load-first minimum SoC: while discharging, the configured floor plus the reserve for later hours that are dearer than now; otherwise the current SoC |
| `sensor.energy_planner_charge_rate` | Battery-first charge rate in % of the inverter |
| `sensor.energy_planner_plan` | Plan table as an attribute (`plan` / `columns`, incl. car energy and SoC) — usable from an ApexCharts card |
| `sensor.energy_planner_car` | What the car controller would do now. Attributes: `label`, `target_amps`, `reason` / `reason_da`, `calls`, `next_window`, `next_start`, `planned_kwh`, `deadline` |
| `sensor.energy_planner_pv_dampening` | Mean solar correction factor in daylight hours. Attributes: `factors` / `factors_csv` (today's 24 factors, as sent to Solcast), `clear_sky_factors`, `manual_hours`, `applied_in_solcast`, `last_pushed`, `solcast_auto` |
| `sensor.energy_planner_cost_today` | Realised grid cost today in DKK. Attributes: `import_kwh`, `export_kwh`, `avg_buy_paid`, `avg_buy_market`, `agreement_pct`, `yesterday_dkk` |

The sidebar panel shows the same plan hour by hour, plus the register values currently in use.

### How the modes map onto the inverter

| Mode | Battery first | Grid charge | Max SoC | Min SoC |
| --- | --- | --- | --- | --- |
| `grid_charge` | on | on | SoC after the last planned grid hour; once reached, grid charging goes off and max SoC rises to the end of the charging run if the sun continues it (checked every minute) | current |
| `solar_charge` | off (load first) | off | – (the planned SoC is shown) | current |
| `solar_charge` once the planned SoC is reached while the plan sells sun | on (hold) | off | current SoC | current |
| `hold` to sell the sun now (the later sun fills the battery, see below) | on | off | current SoC | current |
| `discharge` | off (load first) | off | – | `soc_floor_pct` + what later, dearer hours need before the next charge (the configured floor in the dearest hour) |
| `hold` | off (load first) | off | – | the SoC when the hold started (kept while sun charges the battery) |
| `hold` while the plan sells the sun | on | off | current SoC | current |

`hold` is load first with the floor at the SoC: the battery does not discharge, and surplus sun is
stored instead of sold (also sun the forecast did not expect). Only when the plan sells the sun in
that hour is it battery first with max SoC = SoC, so the sun goes out.

`solar_charge` is always load first with the floor at the SoC: the sun covers the house first and only
the surplus is stored, nothing is bought for it. Battery first is not used for charging from the sun:
it puts the sun in the battery *before* the house, so with little sun the house is bought from the
grid, even at the lowest charge rate (10 % of a 10 kW inverter is 1 kW). When the plan sells part of
the sun in that hour, the battery is charged up to the planned SoC and then held (battery first with
max SoC = SoC, checked every minute), so the rest is sold. The hand-over from grid charging to the sun
is load first too.

**Selling the sun now, filling the battery later:** while the plan charges from the sun, the add-on
checks whether the battery can wait. It counts the later hours of the same sunny stretch (until the sun
is gone or the battery is used) whose sell price is lower than now, and takes their surplus
pessimistically: sun × (1 − margin) minus (house + car) × (1 + margin), at most the battery's charge
power (`solar_sell_now_margin_pct`, 25 %). If that covers what the battery still needs to reach the
planned SoC, and export is allowed now, the hour becomes a hold via battery first with max SoC = SoC:
all the surplus is sold at the higher price now and the battery is filled from the cheaper sun later.
Otherwise the surplus charges the battery in load first. The panel shows the expected later sun, the
margin and what is missing. Within a clock hour, hold and
discharge only switch for at least 0.15 kWh through the battery in the rest of the hour, and floor
changes below 2 percentage points are not written (except when the mode changes). Every value is chosen so a
planner that stops refreshing leaves the inverter at the planned state, not charging on.

## Not in this version

- Temperature dependence of the heat pump (it is part of the base load for now).
- Selling battery energy to the grid.

## Assumptions to check

These are starting values in the add-on options, not measurements:

- Efficiencies: solar → battery 0.97, grid → battery 0.94, battery → house 0.95. The Growatt battery
  in/out counters appear to measure at the battery, so they cannot give the inverter losses.
- Wear cost 0.25 DKK per kWh charged.
- `charge_rate` is treated as a percentage of the inverter's 10 kW (`inverter_kw`).

## Development

The add-on's `icon.png` (256×256) and `logo.png` (500×200) are drawn by `tools/make_icons.py`
(Pillow): run it in the add-on folder to make them again.

```
cd energy-planner/tests && python -m pytest -q
python tools/simulate.py --shaped      # optimiser on real prices/forecast, no Home Assistant needed
python tools/dev_server.py             # the panel against a fake Home Assistant
```

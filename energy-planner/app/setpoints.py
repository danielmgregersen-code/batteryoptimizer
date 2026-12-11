"""Translate the first steps of a plan into the register values the Growatt flow uses today.

Registers (names as in the Node-RED flow):
  battery first on/off, charge-from-grid on/off, battery-first max SoC (target),
  battery-first charge rate (% of inverter), load-first minimum SoC (discharge floor).

How the modes map onto the Growatt priorities (verify on the inverter before writing):
  grid_charge   battery first, charge from grid, max SoC = SoC after the last planned grid hour
  solar_charge  always load first with min SoC = SoC now: the sun covers the house first and only the
                surplus charges the battery, nothing is bought for it. Battery first is never used for
                it - it puts the sun in the battery *before* the house, so the house is bought from the
                grid, even at the lowest charge rate (10 % = 1 kW). When the plan sells part of the sun
                now, the battery stops at the planned SoC (max_soc_pct): adjust_for_soc() then holds via
                battery first with max SoC = SoC, so the rest of the sun is sold.
                Sell now (sell_now_check): when the sun sells dearer now than in the later sun hours and
                those hours' surplus - with an error margin on both sun and use - still fills the battery
                to the planned SoC, the charging waits: hold via battery first with max SoC = SoC now,
                so all the surplus is sold now and the battery is filled later.
  discharge     load first, min SoC = configured floor + what later hours that are *dearer* than now
                need from the battery before it is charged again (the configured floor in the
                dearest hour)
  hold          battery first with max SoC = current SoC and no grid charging: the battery neither
                charges nor discharges, surplus sun is exported. (Load first with a raised floor is
                NOT a hold: in load first surplus sun still goes into the battery.)

Every value is chosen so that, if the planner stops refreshing it, the inverter stops at the
planned state instead of carrying on (no "charge from the grid to 100 %" left behind).

The export limit is set from the hour's sell price (export_allowed); the car-charging guard stays
outside. The export
decision is only reported as a hint.
"""
import math

CHARGE_KW_MIN = 0.05      # below this a step counts as "not charging"
GRID_CHARGE_KW_MIN = 0.1
DISCHARGE_KW_MIN = 0.05
EXPORT_KW_MIN = 0.05
PRICE_EPS = 0.005         # DKK/kWh: a later hour must be dearer than this to get a reserve
SELL_NOW_MARGIN = 0.25    # default error margin on later sun (-) and use (+) for selling the sun now


def _kw(energy, dt):
    return float(energy) / max(float(dt), 1e-6)


def _rate_pct(kw: float, inverter_kw: float) -> int:
    """Charge rate register: % of the inverter, rounded up to 5, within 10..100."""
    rate = math.ceil(kw / inverter_kw * 100.0 / 5.0 - 1e-9) * 5
    return int(min(max(rate, 10), 100))


def step_mode(plan, j: int) -> str:
    """The mode of step j by the same thresholds the setpoints use (for the plan table and chart)."""
    dt = plan.dt[j]
    bat_car = plan.bat_car[j] if plan.bat_car is not None else 0.0
    if _kw(plan.grid_bat[j], dt) > GRID_CHARGE_KW_MIN:
        return "grid_charge"
    if _kw(plan.pv_bat[j], dt) > CHARGE_KW_MIN:
        return "solar_charge"
    if _kw(plan.bat_load[j] + bat_car, dt) > DISCHARGE_KW_MIN:
        return "discharge"
    return "hold"


def export_allowed(sell_hour: float, export_min_price: float) -> bool:
    """Export only while the hour's sell price (what is settled) is at least the limit."""
    return sell_hour is None or export_min_price is None or float(sell_hour) >= float(export_min_price)


def sell_now_check(plan, soc_now_pct: float, target_pct: float, battery, margin: float = SELL_NOW_MARGIN) -> dict:
    """Can the battery wait for later sun so all of this hour's surplus is sold now?

    Counts the later hours of the same sunny stretch (until the sun is gone or the battery is used) whose
    sell price is lower than now: what is stored then costs less in lost sales than storing now. Their
    surplus is taken pessimistically - sun x (1 - margin) minus (house + car) x (1 + margin), at most the
    battery's charge power - and must cover what the battery still needs to reach the planned SoC."""
    T = len(plan)
    cap = battery.capacity_kwh
    need = max(0.0, (float(target_pct) - float(soc_now_pct)) / 100.0 * cap)
    sell0 = float(plan.sell[0])
    later, hours = 0.0, 0
    for k in range(1, T):
        dt = float(plan.dt[k])
        pv = float(plan.pv[k])
        if pv / max(dt, 1e-6) < CHARGE_KW_MIN:
            break                                          # the sun is gone
        car = sum(float(getattr(plan, f)[k]) for f in ("pv_car", "grid_car", "bat_car")
                  if getattr(plan, f, None) is not None)
        bat_out = float(plan.bat_load[k]) + (float(plan.bat_car[k]) if plan.bat_car is not None else 0.0)
        if bat_out / max(dt, 1e-6) > DISCHARGE_KW_MIN:
            break                                          # the battery is used before it is full
        if float(plan.sell[k]) >= sell0 - PRICE_EPS:
            continue                                       # storing then costs as much as now
        surplus = pv * (1.0 - margin) - (float(plan.load[k]) + car) * (1.0 + margin)
        later += min(max(surplus, 0.0), battery.max_power_kw * dt) * battery.eta_pv_bat
        hours += 1
    return {"ok": need > 0.0 and later >= need, "need_kwh": round(need, 2), "later_kwh": round(later, 2),
            "hours": hours, "margin": margin}


def derive_setpoints(plan, soc_now_pct: float, battery, inverter_kw: float,
                     soc_floor_pct: float, soc_ceiling_pct: float, export_min_price: float = None,
                     sell_now_margin: float = SELL_NOW_MARGIN) -> dict:
    T = len(plan)
    cap = battery.capacity_kwh

    def pct(kwh):
        return kwh / cap * 100.0

    def clamp(v):
        return int(min(max(v, soc_floor_pct), soc_ceiling_pct))

    def charging(j):
        return _kw(plan.pv_bat[j] + plan.grid_bat[j], plan.dt[j]) > CHARGE_KW_MIN

    def grid_charging(j):
        return _kw(plan.grid_bat[j], plan.dt[j]) > GRID_CHARGE_KW_MIN

    chg_pv = _kw(plan.pv_bat[0], plan.dt[0])
    chg_grid = _kw(plan.grid_bat[0], plan.dt[0])
    bat_car0 = plan.bat_car[0] if plan.bat_car is not None else 0.0
    dis = _kw(plan.bat_load[0] + bat_car0, plan.dt[0])   # the car counts: on the inverter it is house load
    exp = _kw(plan.pv_exp[0], plan.dt[0])

    grid_charge = grid_charging(0)
    solar_charge = chg_pv > CHARGE_KW_MIN

    if grid_charge:
        mode = "grid_charge"
    elif solar_charge:
        mode = "solar_charge"
    elif dis > DISCHARGE_KW_MIN:
        mode = "discharge"
    else:
        mode = "hold"

    soc_now_ceil = math.ceil(soc_now_pct - 1e-9)
    max_soc = None
    charge_rate = 100
    run_target = None
    charge_via = None
    if mode in ("grid_charge", "solar_charge"):
        # End of the contiguous charging run that starts now ...
        j = 0
        while j + 1 < T and charging(j + 1):
            j += 1
        run_target = clamp(max(math.ceil(pct(plan.soc_end[j]) - 1e-9), soc_now_ceil))
        if mode == "grid_charge":
            # ... but grid charging only up to the SoC after the last planned grid hour in that run.
            # Charging that the plan leaves to the sun must not be done from the grid.
            last_grid = max(k for k in range(j + 1) if grid_charging(k))
            j = last_grid
            charge_rate = _rate_pct(chg_pv + chg_grid, inverter_kw)
        else:
            charge_via = "load_first"
        max_soc = clamp(max(math.ceil(pct(plan.soc_end[j]) - 1e-9), soc_now_ceil))
    sell_now = None
    if mode == "solar_charge" and export_allowed(float(plan.sell[0]), export_min_price):
        sell_now = sell_now_check(plan, soc_now_pct, max_soc, battery, sell_now_margin)
        if sell_now["ok"]:
            # Sell all of this hour's surplus and fill the battery from the cheaper later sun instead.
            mode, charge_via, run_target = "hold", None, None
            exp = exp + chg_pv
            max_soc = None
    hold_via = None
    if mode == "hold":
        # Hold = no discharge. Load first with the floor at the SoC now does that and still lets surplus
        # sun into the battery (a forecast that was too low is not sold off). Only when the plan sells
        # the sun this hour is it battery first with max SoC = SoC now, so the sun goes out instead.
        hold_via = "battery_first" if exp > EXPORT_KW_MIN else "load_first"
        if hold_via == "battery_first":
            max_soc = clamp(soc_now_ceil)

    if mode == "discharge":
        # Hold back only what later, *dearer* hours need before the battery is charged again.
        # In the dearest hour the floor is the configured minimum: an unexpectedly high load is then
        # taken from the battery, at the cost of cheaper later hours (the next replan rebalances).
        reserve = 0.0
        for t in range(1, T):
            if charging(t):
                break
            if plan.buy[t] > plan.buy[0] + PRICE_EPS:
                bat_car_t = plan.bat_car[t] if plan.bat_car is not None else 0.0
                reserve += (plan.bat_load[t] + bat_car_t) / battery.eta_discharge
        floor_pct = math.floor(pct(battery.soc_floor_kwh + reserve) + 1e-9)
        min_soc = clamp(min(floor_pct, soc_now_ceil))
    else:
        min_soc = clamp(soc_now_ceil)

    return {
        "mode": mode,
        "battery_first": mode not in ("discharge",) and hold_via != "load_first" and charge_via != "load_first",
        "hold_via": hold_via,
        "charge_via": charge_via,
        "sell_now": sell_now,
        "grid_charge": bool(grid_charge),
        "max_soc_pct": max_soc,
        "charge_rate_pct": charge_rate,
        "min_soc_pct": min_soc,
        "export_hint": "export" if exp > EXPORT_KW_MIN else "none",
        "charge_kw": round(chg_pv + chg_grid, 2),
        "grid_charge_kw": round(chg_grid, 2),
        "discharge_kw": round(dis, 2),
        # Grid charging stops at max_soc_pct (grid target); when the run continues on sun to
        # run_target_pct, adjust_for_soc() hands over to the sun as soon as the grid target is reached.
        "grid_target_pct": max_soc if mode == "grid_charge" else None,
        "run_target_pct": run_target,
        # Export limit from the current hour's sell price (the hourly price is what is settled).
        "export_allowed": export_allowed(float(plan.sell[0]), export_min_price),
        "export_limit_pct": None if export_min_price is None else (100 if export_allowed(float(plan.sell[0]), export_min_price) else 0),
        "export_sell_price": round(float(plan.sell[0]), 4),
    }


def adjust_for_soc(sp: dict, soc_now_pct: float) -> dict:
    """Setpoints for the SoC right now (checked every minute between plans).

    In grid_charge, once the battery has reached the grid target and the plan continues charging on
    sun (run target higher), switch to solar charging: grid charging off, max SoC = run target. The
    grid still never charges beyond its own target; the sun is not sold while the plan wants it stored.
    As in solar_charge, that is load first with the floor at the SoC: only the surplus sun goes in.

    In solar_charge, when the plan sells part of the sun now and the battery has reached the planned SoC,
    hold via battery first with max SoC = SoC: the battery takes no more and the rest of the sun is sold.
    """
    if sp.get("mode") == "solar_charge":
        target = sp.get("max_soc_pct")
        if sp.get("export_hint") != "export" or target is None or soc_now_pct < target - 0.5:
            return sp
        out = dict(sp)
        soc = int(math.ceil(soc_now_pct - 1e-9))
        out.update(mode="hold", hold_via="battery_first", charge_via=None, battery_first=True,
                   max_soc_pct=soc, min_soc_pct=soc, charge_rate_pct=100, target_reached=True)
        return out
    if sp.get("mode") != "grid_charge":
        return sp
    grid, run = sp.get("grid_target_pct"), sp.get("run_target_pct")
    if grid is None or run is None or run <= grid or soc_now_pct < grid - 0.5:
        return sp
    out = dict(sp)
    out.update(mode="solar_charge", grid_charge=False, max_soc_pct=run, handed_over=True,
               charge_via="load_first", battery_first=False, charge_rate_pct=100,
               min_soc_pct=int(math.ceil(soc_now_pct - 1e-9)))
    return out

import math

import numpy as np
import pytest

from optimizer import BatteryParams, solve, terminal_value_for
from setpoints import derive_setpoints

CAP = 7.75
P = BatteryParams(CAP, 4.0, 0.775, CAP, 0.97, 0.94, 0.95, 0.0)
BUY_CHEAP_NIGHT = [0.5] * 2 + [1.5] * 11 + [3.0] * 4 + [1.5] * 3


def plan_for(buy, soc_pct, pv=None, load=0.7, sell=0.3):
    T = len(buy)
    return solve(buy, [sell] * T if np.isscalar(sell) else sell, pv or [0.0] * T, [load] * T, np.ones(T),
                 CAP * soc_pct / 100, P, terminal_value_for(buy, P))


def sp(plan, soc_pct):
    return derive_setpoints(plan, soc_pct, P, 10.0, 10, 100)


def test_night_grid_charge_sets_battery_first_target_and_rate():
    s = sp(plan_for(BUY_CHEAP_NIGHT, 10), 10)
    assert s["mode"] == "grid_charge" and s["battery_first"] and s["grid_charge"]
    assert s["max_soc_pct"] == 100                       # the run of cheap hours fills the battery
    assert 10 <= s["charge_rate_pct"] <= 100 and s["charge_rate_pct"] % 5 == 0
    # 2.98 kWh stored in the first cheap hour (the full 4 kW is saved for the later one) = 3.2 kW from
    # the grid = 32 % of a 10 kW inverter, rounded up to the next 5 %
    assert s["charge_rate_pct"] == 35


def test_dearest_hour_may_use_the_battery_down_to_the_configured_floor():
    buy = [3.0] * 3 + [1.0] * 3                           # peak now (and as dear later), cheap after
    s = sp(plan_for(buy, 80, load=1.0), 80)
    assert s["mode"] == "discharge" and not s["battery_first"]
    # no later hour is dearer than now: nothing is held back
    assert s["min_soc_pct"] == 10 and s["max_soc_pct"] is None


def test_floor_reserves_only_for_dearer_hours_later():
    buy = [2.5, 3.0, 3.0, 1.0, 1.0]
    plan = plan_for(buy, 60, load=1.0)
    s = sp(plan, 60)
    assert s["mode"] == "discharge"
    # 10 % + what the two 3.0 hours take from the battery: 2 x 1 kWh / 0.95 of 7.75 kWh = 27.2 %
    reserve = float((plan.bat_load[1:3]).sum()) / P.eta_discharge
    assert reserve == pytest.approx(2.0 / 0.95, abs=0.01)
    assert s["min_soc_pct"] == math.floor(10 + reserve / CAP * 100)
    assert s["min_soc_pct"] <= math.floor(plan.soc_end[0] / CAP * 100)    # the plan stays reachable


def test_no_reserve_beyond_the_next_charging():
    buy = [2.5, 0.5, 3.0, 3.0]                            # discharge now, refill at 0.5, then the peak
    plan = plan_for(buy, 40, load=1.0)
    assert plan.grid_bat[1] > 0.1
    s = sp(plan, 40)
    assert s["mode"] == "discharge" and s["min_soc_pct"] == 10


def test_car_drawing_from_the_battery_counts_in_the_reserve():
    buy = [2.5, 3.0, 3.0, 1.0, 1.0]
    plan = plan_for(buy, 60, load=1.0)
    without = sp(plan, 60)["min_soc_pct"]
    plan.bat_car[1] = 0.95                                # the car takes 0.95 kWh in a dearer hour
    assert sp(plan, 60)["min_soc_pct"] == math.floor(10 + (2.0 / 0.95 + 1.0) / CAP * 100)
    assert sp(plan, 60)["min_soc_pct"] > without


def test_hold_is_load_first_with_the_floor_at_the_soc_now():
    # a bit cheaper now (but not enough to grid-charge for the peak): buy now, keep the battery
    buy = [2.8, 3.0, 3.0]
    s = sp(plan_for(buy, 40, load=1.5), 40)
    assert s["mode"] == "hold" and s["hold_via"] == "load_first"
    # load first with min SoC = SoC now: no discharge, and unplanned surplus sun goes into the battery
    assert not s["battery_first"] and not s["grid_charge"]
    assert s["max_soc_pct"] is None and s["min_soc_pct"] == 40


def test_selling_the_sun_is_a_hold_not_load_first():
    """0.1.0 mapped this to load first, where surplus sun goes into the battery anyway."""
    buy = [1.8] * 4 + [2.4] * 4 + [0.6] * 6 + [2.4] * 4
    sell = [1.6] * 4 + [0.5] * 14
    pv = [3.0] * 4 + [0.0] * 14
    s = sp(plan_for(buy, 30, pv=pv, load=0.5, sell=sell), 30)
    assert s["mode"] == "hold" and s["export_hint"] == "export" and s["hold_via"] == "battery_first"
    assert s["battery_first"] and s["max_soc_pct"] == 30          # the sun is sold, not stored


def test_grid_charge_target_leaves_room_for_the_planned_sun():
    """Grid to 55 % then sun to 100 %: the grid target must be 55 %, not 100 %."""
    buy = [0.6] + [1.0] * 3 + [3.0] * 6
    pv = [0.0, 1.5, 1.5, 1.5] + [0.0] * 6
    T = len(buy)
    plan = solve(buy, [0.2] * T, pv, [0.3] * 4 + [1.2] * 6, np.ones(T), CAP * 0.1,
                 BatteryParams(CAP, 4.0, 0.775, CAP, 0.97, 0.94, 0.95, 0.25), terminal_value_for(buy, P))
    assert plan.grid_bat[0] > 1.0 and plan.pv_bat[1:4].sum() > 3.0
    s = sp(plan, 10)
    expected = math.ceil(plan.soc_end[0] / CAP * 100 - 1e-9)
    assert s["mode"] == "grid_charge" and s["max_soc_pct"] == expected and s["max_soc_pct"] < 70


def test_partial_solar_storage_caps_the_charge_rate():
    # sell is high now and low later: store only what the evening needs, sell the rest now
    buy = [2.0] * 2 + [3.0] * 2
    sell = [1.5, 0.2, 0.2, 0.2]
    s = sp(plan_for(buy, 10, pv=[6.0, 0, 0, 0], load=1.0, sell=sell), 10)
    assert s["mode"] == "solar_charge" and s["export_hint"] == "export"
    assert not s["battery_first"] and s["charge_via"] == "load_first"


def test_solar_charge_stores_only_the_surplus_in_load_first():
    # the sun covers the house and the rest goes into the battery: load first does exactly that, with
    # the floor at the SoC now; battery first would put all the sun in the battery and buy the house
    buy = [1.0] * 3 + [3.0] * 3
    pv = [3.0, 0, 0, 0, 0, 0]
    plan = plan_for(buy, 20, pv=pv, load=0.5, sell=0.1)
    assert plan.grid_load[0] < 0.01
    s = sp(plan, 20)
    assert s["mode"] == "solar_charge" and not s["battery_first"] and not s["grid_charge"]
    assert s["charge_via"] == "load_first" and s["min_soc_pct"] == 20
    assert s["max_soc_pct"] is not None and s["max_soc_pct"] > 20


def test_small_sun_at_a_high_sell_price_does_not_buy_the_house_load():
    # 10:34 on a dear day: 94 %, 1.1 kW sun, the house uses 0.6 kW, sell 1.35 kr now and 1.19 kr later
    buy = [2.6, 2.5, 2.4, 3.5, 4.2, 4.2]
    sell = [1.35, 1.19, 1.1, 1.8, 2.5, 2.5]
    pv = [1.1, 1.03, 0.8, 0, 0, 0]
    s = sp(plan_for(buy, 94, pv=pv, load=0.6, sell=sell), 94)
    assert not s["grid_charge"]
    if s["mode"] == "solar_charge":
        assert not s["battery_first"] and s["charge_via"] == "load_first" and s["min_soc_pct"] == 94


def test_solar_charge_is_load_first_even_when_storing_sun_while_buying_the_house():
    from types import SimpleNamespace

    class Plan(SimpleNamespace):
        def __len__(self):
            return 3
    z = np.zeros(3)
    plan = Plan(dt=np.ones(3), pv_bat=np.array([1.2, 0, 0]), grid_bat=z, bat_load=z, bat_car=None,
                pv_exp=z, grid_load=np.array([0.5, 0, 0]), soc_end=np.array([4.0, 4.0, 4.0]),
                buy=np.array([1.0, 3.0, 3.0]), sell=np.array([0.2] * 3), pv=np.array([1.2, 0, 0]),
                load=np.array([0.5, 0.5, 0.5]))
    s = sp(plan, 35)
    assert s["mode"] == "solar_charge" and not s["battery_first"] and s["charge_via"] == "load_first"
    assert s["min_soc_pct"] == 35


def test_partial_storage_sells_the_rest_once_the_planned_soc_is_reached():
    from setpoints import adjust_for_soc
    buy = [2.0] * 2 + [3.0] * 2
    sell = [1.5, 0.2, 0.2, 0.2]
    s = sp(plan_for(buy, 10, pv=[6.0, 0, 0, 0], load=1.0, sell=sell), 10)
    assert s["mode"] == "solar_charge" and not s["battery_first"]
    assert adjust_for_soc(s, 10) is s                     # below the target: load first stores the surplus
    at = adjust_for_soc(s, s["max_soc_pct"])
    assert at["mode"] == "hold" and at["battery_first"] and at["hold_via"] == "battery_first"
    assert at["max_soc_pct"] == s["max_soc_pct"] and at["target_reached"]
    # without export in the plan, reaching the target changes nothing (the plan stores all the surplus)
    s2 = sp(plan_for([1.0] * 3 + [3.0] * 3, 20, pv=[3.0, 0, 0, 0, 0, 0], load=0.5, sell=0.1), 20)
    assert adjust_for_soc(s2, 100) is s2


def test_export_hint_when_the_plan_sells_sun_now():
    buy = [2.0] * 3
    pv = [2.0, 0, 0]
    s = sp(plan_for(buy, 100, pv=pv, load=0.2, sell=1.8), 100)
    assert s["export_hint"] == "export"


def test_grid_then_sun_has_two_targets_and_hands_over_to_the_sun():
    from setpoints import adjust_for_soc
    buy = [0.6] + [1.0] * 3 + [3.0] * 6
    pv = [0.0, 1.5, 1.5, 1.5] + [0.0] * 6
    T = len(buy)
    plan = solve(buy, [0.2] * T, pv, [0.3] * 4 + [1.2] * 6, np.ones(T), CAP * 0.1,
                 BatteryParams(CAP, 4.0, 0.775, CAP, 0.97, 0.94, 0.95, 0.25), terminal_value_for(buy, P))
    s = sp(plan, 10)
    assert s["mode"] == "grid_charge" and s["grid_target_pct"] == s["max_soc_pct"] < s["run_target_pct"]
    grid, run = s["grid_target_pct"], s["run_target_pct"]
    below = adjust_for_soc(s, grid - 3)
    assert below is s                                         # still charging from the grid to its target
    at = adjust_for_soc(s, grid)
    assert at["mode"] == "solar_charge" and not at["grid_charge"]
    assert at["charge_via"] == "load_first" and not at["battery_first"]     # the sun covers the house
    assert at["max_soc_pct"] == run and at["handed_over"]


def test_no_hand_over_without_sun_after_the_grid_charge():
    from setpoints import adjust_for_soc
    s = sp(plan_for(BUY_CHEAP_NIGHT, 10), 10)
    assert s["mode"] == "grid_charge" and s["run_target_pct"] == s["grid_target_pct"]
    assert adjust_for_soc(s, 100) is s
    hold = sp(plan_for([2.8, 3.0, 3.0], 40, load=1.5), 40)
    assert adjust_for_soc(hold, 40) is hold


def test_export_allowed_from_the_hourly_price():
    from setpoints import export_allowed
    assert not export_allowed(-0.01, 0.0) and export_allowed(0.0, 0.0) and export_allowed(0.05, 0.0)
    assert export_allowed(-1.0, None)
    s = derive_setpoints(plan_for([2.0] * 3, 50, sell=[-0.05, 0.3, 0.3]), 50, P, 10.0, 10, 100, export_min_price=0.0)
    assert s["export_allowed"] is False and s["export_limit_pct"] == 0 and s["export_sell_price"] == -0.05


def test_no_export_limit_without_export_control():
    s = derive_setpoints(plan_for([2.0] * 3, 50, sell=[-0.05, 0.3, 0.3]), 50, P, 10.0, 10, 100)
    assert s["export_limit_pct"] is None and s["export_allowed"] is True



def test_the_lp_case_from_a_dear_morning_sells_now_or_stores_only_the_surplus():
    from setpoints import sell_now_check
    sell = [1.35, 1.19, 1.1, 1.0, 1.0, 1.8, 2.5, 2.5]
    pv = [1.1, 1.5, 2.0, 1.5, 0.8, 0, 0, 0]
    buy = [2.6, 2.5, 2.4, 2.4, 2.6, 3.5, 4.2, 4.2]
    plan = plan_for(buy, 94, pv=pv, load=0.6, sell=sell)
    assert sell_now_check(plan, 94, 100, P, 0.25)["ok"]
    s = sp(plan, 94)
    assert not s["grid_charge"]
    assert s["mode"] != "solar_charge" or not s["battery_first"]       # never sun into the battery before the house


def test_sell_now_check_needs_enough_later_sun_and_a_lower_later_price():
    from types import SimpleNamespace
    from setpoints import sell_now_check

    class Plan(SimpleNamespace):
        def __len__(self):
            return len(self.sell)

    def plan(sell, pv, load=0.6):
        n = len(sell)
        z = np.zeros(n)
        return Plan(dt=np.ones(n), sell=np.array(sell), pv=np.array(pv), load=np.full(n, load),
                    pv_bat=np.r_[0.5, z[1:]], grid_bat=z, bat_load=z, bat_car=None, pv_car=None, grid_car=None,
                    pv_exp=z, grid_load=z, soc_end=np.full(n, 7.75), buy=np.full(n, 2.5))
    # need 6 % of 7.75 = 0.47 kWh; later surplus 1.5 x 0.75 - 0.6 x 1.25 = 0.375 x 0.97 per hour
    assert sell_now_check(plan([1.35, 1.19, 1.19, 0], [1.1, 1.5, 1.5, 0]), 94, 100, P, 0.25)["ok"]
    assert not sell_now_check(plan([1.35, 1.19, 0], [1.1, 1.5, 0]), 94, 100, P, 0.25)["ok"]       # one hour: too little
    assert not sell_now_check(plan([1.35, 1.6, 1.6, 0], [1.1, 1.5, 1.5, 0]), 94, 100, P, 0.25)["ok"]  # later is dearer
    assert not sell_now_check(plan([1.35, 1.19, 1.19, 0], [1.1, 1.5, 1.5, 0]), 94, 100, P, 0.6)["ok"]  # bigger margin


def test_sell_now_turns_solar_charging_into_a_battery_first_hold():
    from types import SimpleNamespace

    class Plan(SimpleNamespace):
        def __len__(self):
            return len(self.sell)
    n = 4
    z = np.zeros(n)
    plan = Plan(dt=np.ones(n), sell=np.array([1.35, 1.19, 1.19, 0.5]), pv=np.array([1.1, 2.0, 2.0, 0.0]),
                load=np.full(n, 0.6), pv_bat=np.array([0.3, 0.2, 0.0, 0.0]), grid_bat=z, bat_load=z, bat_car=None,
                pv_car=None, grid_car=None, pv_exp=np.array([0.2, 1.2, 1.4, 0]), grid_load=z,
                soc_end=np.array([7.6, 7.75, 7.75, 7.75]), buy=np.full(n, 2.5))
    s = sp(plan, 94)
    assert s["sell_now"]["ok"]
    assert s["mode"] == "hold" and s["battery_first"] and s["hold_via"] == "battery_first"
    assert s["max_soc_pct"] == 94 and s["min_soc_pct"] <= 94 and s["export_hint"] == "export"
    # the same plan without cheaper later sun keeps charging the surplus in load first
    plan.sell = np.array([1.35, 1.6, 1.6, 0.5])
    s = sp(plan, 94)
    assert s["mode"] == "solar_charge" and s["charge_via"] == "load_first" and not s["sell_now"]["ok"]

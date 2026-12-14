"""Budget arithmetic and API input contract, without a database."""
from copy import deepcopy
from decimal import localcontext
import random

import pytest
from pydantic import ValidationError

from app.schemas.budget import METRICS, Cutoff, PlanInput, SavePlan
from app.services.budget_analysis import canonical, compare, preview
from app.services.management_analysis import ManagementError


def example():
    return dict(year=2026, scenario="Основний", opening_cash="10",
                months=[dict(month=n, sales="120", purchases="70", payroll="50", opex="80",
                             capex="10.1", cash_in="21.00", cash_out="30.01") for n in range(1, 13)])


def plan():
    return canonical(PlanInput(**example()))


def actuals(count, **changes):
    return dict(warnings=[], sources=[], months=[
        dict({**row, "available": True, "warnings": []}, **changes) for row in plan()["months"][:count]])


@pytest.mark.parametrize("key", METRICS)
@pytest.mark.parametrize("amount", ["-1", "5.123", True, 0, 0.1, "1e2", None, " 5", "00.10", "1\n",
                                    "10000000000000000.00", "NaN", "5,01"])
def test_no_lossy_or_ambiguous_plan_amounts(key, amount):
    data = example()
    data["months"][4][key] = amount
    with pytest.raises(ValidationError):
        PlanInput(**data)


@pytest.mark.parametrize("change", [
    {"year": True}, {"year": "2026"}, {"year": 1999}, {"year": 9999}, {"scenario": " "},
    {"scenario": "x\ny"}, {"scenario": "А" * 61}, {"opening_cash": "-1.01"}, {"company_id": 1},
    {"through": 3}, {"actuals": {}}, {"opening_cash": 1.0}, {"actor_id": 4}, {"revision": 1},
])
def test_invalid_header_or_injected_server_data(change):
    with pytest.raises(ValidationError):
        PlanInput(**{**example(), **change})


@pytest.mark.parametrize("key", METRICS)
def test_missing_is_not_zero(key):
    data = example()
    del data["months"][-1][key]
    with pytest.raises(ValidationError):
        PlanInput(**data)


@pytest.mark.parametrize("case", ["missing", "extra", "duplicated", "unordered", "boolean", "derived"])
def test_month_coverage(case):
    data = example()
    months = data["months"]
    if case == "missing":
        months.pop()
    elif case == "extra":
        months.append(months[0])
    elif case == "duplicated":
        months[0] = months[2]
    elif case == "unordered":
        months.reverse()
    elif case == "boolean":
        months[0]["month"] = True
    else:
        months[0]["net_flow"] = "500"
    with pytest.raises(ValidationError):
        PlanInput(**data)


@pytest.mark.parametrize("n", [0, 13, True, 1.0, "4"])
def test_cutoff(n):
    with pytest.raises(ValidationError):
        Cutoff(through=n)


@pytest.mark.parametrize("extra", [{"replaces_id": 1}, {"reason": "new"}, {"derived_from_id": 0},
                                    {"replaces_id": 2, "reason": "  "}, {"request_key": "tiny"}])
def test_revision_requires_complete_correction(extra):
    with pytest.raises(ValidationError):
        SavePlan(**{**example(), "request_key": "budget-1", **extra})


def test_version_and_reference_fields_not_in_financial_content():
    command = SavePlan(**{**example(), "request_key": "budget-1", "scenario": "  Основний   ",
                          "replaces_id": 1, "reason": "Нові ціни", "derived_from_id": 3})
    assert canonical(command) == plan()


def test_independent_budgets_and_monthly_carry():
    data = plan()
    value = preview(data)
    assert value["totals"] == dict(sales="1440.00", purchases="840.00", payroll="600.00", opex="960.00",
                                   capex="121.20", cash_in="252.00", cash_out="360.12", net_flow="-108.12",
                                   opening_cash="10.00", closing_cash="-98.12")
    assert value["deficit_months"] == list(range(2, 13))
    assert value["months"][0]["closing_cash"] == value["months"][1]["opening_cash"] == "0.99"
    assert data == plan()


def test_forecast_delta_full_year_vs_ytd_and_negative_net_denominator():
    result = compare(plan(), actuals(2, sales="90.00", cash_out="25.00"), 2)
    assert result["totals"]["sales"] == dict(plan="1440.00", plan_to_date="240.00", actual="180.00",
        variance="-60.00", variance_pct="-25.00", forecast="1380.00")
    assert result["totals"]["net_flow"]["variance_pct"] == "55.60"
    assert result["months"][2]["metrics"]["sales"] == dict(plan="120.00", actual=None, variance=None,
                                                            variance_pct=None, forecast="120.00")
    assert result["forecast_closing_cash"] == "-88.10"
    assert result["forecast_deficit_months"] == list(range(3, 13))


def test_unavailable_month_invalidates_actual_total_but_keeps_clear_forecast():
    rows = actuals(3, sales="20.00", cash_in="22.00")
    rows["months"][1].update(available=False, warnings=["Чернетки"])
    result = compare(plan(), rows, 3)
    assert result["unavailable_months"] == [2]
    assert result["warnings"][0] == "Чернетки"
    assert result["totals"]["sales"]["actual"] is result["totals"]["sales"]["variance"] is None
    assert result["months"][1]["metrics"]["cash_in"]["forecast"] == "21.00"
    assert result["totals"]["sales"]["forecast"] == "1240.00"
    assert result["forecast_closing_cash"] == "-96.12"


def test_reversal_zero_target_and_last_period():
    data = plan()
    data["months"][0]["sales"] = "0.00"
    rows = actuals(12, sales="-0.01", cash_in="0.00", cash_out="0.00")
    result = compare(data, rows, 12)
    assert result["months"][0]["metrics"]["sales"]["variance_pct"] is None
    assert result["totals"]["sales"]["forecast"] == result["totals"]["sales"]["actual"] == "-0.12"
    assert result["forecast_closing_cash"] == "10.00" and not result["forecast_deficit_months"]


def test_extreme_amounts_and_half_up_without_ambient_rounding():
    data = example()
    for m in data["months"]:
        m.update(sales="200", capex="9999999999999999.99")
    with localcontext() as ctx:
        ctx.prec = 2
        value = canonical(PlanInput(**data))
        assert preview(value)["totals"]["capex"] == "119999999999999999.88"
        assert compare(value, actuals(1, sales="199.99"), 1)["totals"]["sales"]["variance_pct"] == "-0.01"


@pytest.mark.parametrize("case", ["missing", "duplicate", "subcent", "float"])
def test_invalid_actual_feed(case):
    rows = actuals(3)
    if case == "missing":
        rows["months"].pop()
    else:
        rows["months"][0].update({"duplicate": {"month": 2}, "subcent": {"cash_out": "0.001"},
                                   "float": {"payroll": 1.5}}[case])
    with pytest.raises(ManagementError):
        compare(plan(), rows, 3)


def test_reconcile_forecast_for_every_cutoff():
    rng = random.Random(1601)
    data = plan()
    for cutoff in range(1, 13):
        rows = actuals(cutoff)
        for row in rows["months"]:
            for key in METRICS:
                row[key] = str(rng.randint(-500, 300))
        unchanged = deepcopy(rows)
        result = compare(data, rows, cutoff)
        assert rows == unchanged
        for key in METRICS:
            expected = sum(int(r[key])*100 for r in rows["months"]) + sum(
                int(m[key].replace(".", "")) for m in data["months"][cutoff:])
            assert int(result["totals"][key]["forecast"].replace(".", "")) == expected
        assert result["forecast_closing_cash"] == result["months"][-1]["forecast_closing_cash"]

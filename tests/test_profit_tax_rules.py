"""Calendar, threshold and arithmetic controls for the ordinary 2026 preview."""
from datetime import date, datetime
from decimal import Decimal as D, ROUND_DOWN, localcontext

import pytest

from app.services.profit_tax_rules import calculate_profit_tax, period_for


Q1, H1, NINE, YEAR = (date(2026, m, d) for m, d in ((3, 31), (6, 30), (9, 30), (12, 31)))


def preview(**changes):
    inputs = dict(end=YEAR, prior_income=D("2000000"), income=D("1000000"),
                  expenses=D("700000"), differences_mode="all", increase=D("0"),
                  decrease=D("0"), previous_tax=D("0"))
    return calculate_profit_tax(**{**inputs, **changes})


@pytest.mark.parametrize("end", [Q1, H1, NINE, YEAR])
def test_quarterly_period_always_starts_on_first_of_january(end):
    assert period_for(end=end, prior_income=D("40000000.01")) == (date(2026, 1, 1), "quarterly")


@pytest.mark.parametrize("end", [Q1, H1, NINE])
def test_at_limit_annual_only(end):
    assert period_for(end=YEAR, prior_income=D("40000000.00")) == (date(2026, 1, 1), "annual")
    with pytest.raises(ValueError, match="річний період"):
        preview(end=end, prior_income=D("40000000.00"))


@pytest.mark.parametrize("end", [date(2025, 12, 31), date(2027, 3, 31), date(2026, 7, 1),
                                 date(2026, 3, 30), datetime(2026, 12, 31), "2026-03-31", None])
def test_rejects_another_version_partial_or_untyped_period(end):
    with pytest.raises(ValueError, match="2026"):
        preview(end=end)


def test_control_amounts_and_no_implicit_differences():
    assert preview() == {
        "frequency": "annual", "financial_result": D("300000.00"),
        "taxable_result": D("300000"), "rate": D("0.18"),
        "tax": D("54000"), "tax_due": D("54000"),
    }
    assert preview(increase=D("20000"), decrease=D("10000"))["tax_due"] == D("55800")


@pytest.mark.parametrize("end", [Q1, H1, NINE])
def test_low_interim_revenue_does_not_authorise_waiver(end):
    with pytest.raises(ValueError, match="40 млн"):
        preview(end=end, prior_income=D("40000000.01"), differences_mode="waiver")


def test_annual_election_does_not_erase_mandatory_exceptions_or_quarterly_tax():
    case = preview(prior_income=D("40000000.01"), income=D("40000000.00"),
                   expenses=D("39900000"), differences_mode="waiver",
                   increase=D("10000"), decrease=D("30000"), previous_tax=D("18000"))
    assert case["frequency"] == "quarterly"
    assert case["taxable_result"] == D("80000")
    assert case["tax"] == D("14400")
    assert case["tax_due"] == D("-3600")


def test_current_annual_threshold_does_not_change_reporting_frequency():
    case = preview(income=D("40000000.01"), prior_income=D("40000000"))
    assert case["frequency"] == "annual"
    with pytest.raises(ValueError, match="40 млн"):
        preview(income=D("40000000.01"), differences_mode="waiver")


@pytest.mark.parametrize("end, prior", [(YEAR, "40000000"), (Q1, "40000000.01")])
def test_no_prior_year_tax_offset_in_first_period(end, prior):
    with pytest.raises(ValueError, match="першого"):
        preview(end=end, prior_income=D(prior), previous_tax=D("1"))


def test_cumulative_tax_becoming_loss_preserves_signed_change():
    case = preview(end=H1, prior_income=D("41000000"), income=D("600000"),
                   previous_tax=D("5000"))
    assert case["taxable_result"] == D("-100000")
    assert case["tax"] == 0
    assert case["tax_due"] == D("-5000")
    assert preview(income=D("600000"), increase=D("200000"))["tax"] == D("18000")


@pytest.mark.parametrize("income, expenses, result, taxable, tax", [
    ("2.49", "0", "2.49", "2", "0"),
    ("2.50", "0", "2.50", "3", "1"),
    ("25.49", "0.49", "25.00", "25", "5"),
    ("1000.20", "997.70", "2.50", "3", "1"),
    ("0", "2.50", "-2.50", "-3", "0"),
    ("9999999999999999.99", "9999999999999975.49", "24.50", "25", "5"),
])
def test_round_once_per_output_field_independent_of_callers_decimal_context(
    income, expenses, result, taxable, tax,
):
    with localcontext() as ctx:
        ctx.prec, ctx.rounding = 3, ROUND_DOWN
        case = preview(income=D(income), expenses=D(expenses))
    assert case["financial_result"] == D(result)
    assert case["taxable_result"] == D(taxable)
    assert case["tax"] == D(tax)


@pytest.mark.parametrize("key", ["prior_income", "income", "expenses", "increase", "decrease", "previous_tax"])
@pytest.mark.parametrize("bad", [None, "1", True, 1.0, D("-0.01"), D("1.001"),
                                 D("NaN"), D("sNaN"), D("Infinity"), D("1e16")])
def test_invalid_amounts_never_rounded_or_coerced(key, bad):
    with pytest.raises(ValueError):
        preview(**{key: bad})


@pytest.mark.parametrize("key", ["increase", "decrease", "previous_tax"])
def test_require_whole_hryvnias_for_declared_amounts(key):
    with pytest.raises(ValueError, match="цілих гривнях"):
        preview(prior_income=D("41000000"), **{key: D("1.01")})


@pytest.mark.parametrize("mode", [None, False, "", "automatic", "Waiver"])
def test_require_explicit_differences_rule(mode):
    with pytest.raises(ValueError, match="порядок"):
        preview(differences_mode=mode)

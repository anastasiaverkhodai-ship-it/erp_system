"""Calendar, scope and arithmetic checks for the standard 2026 tax register."""
from datetime import date, datetime
from decimal import Decimal as D, localcontext

import pytest

from app.services.profit_tax_depreciation import _schedule, read_tax_depreciation


def _case(**overrides):
    args = dict(in_service_date=date(2026, 1, 31), end=date(2026, 3, 31), tax_group=4,
                original_cost=D("120000.00"), salvage_value=D("0"), useful_life_months=36)
    return _schedule(**{**args, **overrides})


@pytest.mark.parametrize("group,life,tax_life,monthly", [
    (4, 36, 60, "2000.00"), (5, 60, 60, "2000.00"), (6, 36, 48, "2500.00"),
    (4, 72, 72, "1666.67"), (5, 61, 61, "1967.21"), (6, 60, 60, "2000.00"),
])
def test_tax_life_is_the_longer_term(group, life, tax_life, monthly):
    result, rows = _case(tax_group=group, useful_life_months=life)
    assert result == tax_life
    assert [row[0] for row in rows] == [date(2026, 2, 28), date(2026, 3, 31)]
    assert [row[2] for row in rows] == [D(monthly), D(monthly)]
    if life >= tax_life:
        assert all(book == tax for _, book, tax in rows)


def test_next_month_and_no_charge_during_commissioning_month():
    assert _case(in_service_date=date(2026, 3, 1))[1] == []
    _, annual = _case(end=date(2026, 12, 31))
    assert len(annual) == 11 and annual[-1][0] == date(2026, 12, 31)
    assert sum(row[1] for row in annual) == D("36666.63")
    assert sum(row[2] for row in annual) == D("22000.00")


def test_salvage_is_excluded_and_rounding_is_monthly_regardless_of_caller_precision():
    with localcontext() as ctx:
        ctx.prec = 5
        _, rows = _case(original_cost=D("20000.01"), salvage_value=D("1999.71"))
    assert rows[0][1:] == (D("500.01"), D("300.01"))


@pytest.mark.parametrize("change", [
    dict(tax_group=7), dict(tax_group=4.0), dict(tax_group=True),
    dict(in_service_date=date(2025, 12, 31)), dict(in_service_date=date(2026, 4, 1)),
    dict(in_service_date=None), dict(end=date(2026, 2, 28)), dict(end=date(2027, 3, 31)),
    dict(end=datetime(2026, 3, 31)), dict(original_cost=D("20000.00")),
    dict(original_cost=D("20000.001")), dict(original_cost=120000.0),
    dict(salvage_value=D("-1")), dict(salvage_value=D("NaN")),
    dict(salvage_value=D("120000")), dict(salvage_value=D("119999.99")),
    dict(useful_life_months=12), dict(useful_life_months=13.0),
])
def test_no_guessing_outside_verified_scope(change):
    with pytest.raises(ValueError):
        _case(**change)


@pytest.mark.asyncio
@pytest.mark.parametrize("change", [
    dict(company_id=True), dict(asset_id=0), dict(no_special_rules=False),
    dict(business_use=1), dict(business_use=False), dict(source="  "),
    dict(source="Акт\n№1"), dict(source="а" * 241),
])
async def test_confirmations_are_required_before_accessing_data(change):
    args = dict(company_id=1, asset_id=2, end=date(2026, 3, 31), tax_group=4,
                no_special_rules=True, business_use=True, source="Акт №1")
    with pytest.raises(ValueError):
        await read_tax_depreciation(None, **{**args, **change})

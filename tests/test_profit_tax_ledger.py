"""Non-posting checks of period classification and VAT reconciliation."""
from collections import defaultdict
from decimal import Decimal
from types import SimpleNamespace

import pytest

from app.services.profit_tax_ledger import _classify, _vat_check


@pytest.mark.parametrize("code, kind, expected", [
    ("702", "income", "income"), ("704", "income", "income"),
    ("71", "income", "income"), ("732", "income", "income"),
    ("746", "income", "income"), ("902", "expense", "expenses"),
    ("92", "expense", "expenses"), ("973", "expense", "expenses"),
    ("91", "expense", "allocation"), ("83", "expense", "allocation"),
    ("98", "expense", None), ("981", "expense", None), ("311", "asset", None),
    ("441", "equity", None), ("641", "liability", None), ("01", "off_balance", None),
    ("702", "expense", "unsupported"), ("90", "asset", "unsupported"),
    ("705", "income", "unsupported"), ("76", "income", "unsupported"),
    ("98", "income", "unsupported"), ("301", "income", "unsupported"),
    ("919", "liability", "unsupported"), ("990", "expense", "unsupported"),
])
def test_profit_chart_requires_valid_account_and_type(code, kind, expected):
    assert _classify(code, kind) == expected


def _check(pending, amount, **values):
    data = dict(id=1, reversal_of_id=None, sales_recognition_event_id=None,
                sales_return_recognition_event_id=None, sale_allocation=2, tax_allocation=None,
                bridge_allocation=None, corrected_return=None, sale_gross=Decimal("1200.00"),
                sale_vat=Decimal("200.00"), sale_currency="UAH", return_currency="UAH",
                return_gross=Decimal("120.00"), return_vat=Decimal("20.00"))
    warnings = set()
    _vat_check(SimpleNamespace(**(data | values)), Decimal(amount), pending, warnings)
    return warnings


@pytest.mark.parametrize("sign", [1, -1])
def test_partial_prepaid_sale_matched_per_fulfillment_even_for_reversal(sign):
    pending = defaultdict(Decimal)
    rev = 9 if sign < 0 else None
    assert not _check(pending, 1200 * sign, sales_recognition_event_id=7, reversal_of_id=rev)
    assert pending["sale", 2] == 200 * sign
    assert not _check(pending, -70 * sign, tax_allocation=2)
    assert not _check(pending, -130 * sign, bridge_allocation=3)
    assert sum(pending.values()) == 0 and all(pending.values())  # different supplies
    assert not _check(pending, 130 * sign, bridge_allocation=3)
    assert not _check(pending, -130 * sign, bridge_allocation=2)
    assert not any(pending.values())


def test_vat_credit_on_return_needs_its_own_correction_source():
    pending = defaultdict(Decimal)
    assert not _check(pending, "-120", sales_return_recognition_event_id=7)
    assert not _check(pending, "19.99", corrected_return=7)
    assert pending["return", 7] == Decimal("-0.01")
    assert not _check(pending, ".01", corrected_return=7)
    assert not any(pending.values())


@pytest.mark.parametrize("amount, payload", [
    ("1200", dict(sales_recognition_event_id=1, sale_currency="EUR")),
    ("1200", dict(sales_recognition_event_id=1, sale_allocation=None)),
    ("1199.99", dict(sales_recognition_event_id=1)),
    ("1200", dict(sales_recognition_event_id=2, reversal_of_id=1)),
    ("-120.01", dict(sales_return_recognition_event_id=2)),
    ("-120", dict(sales_return_recognition_event_id=2, return_currency="USD")),
])
def test_commercial_event_must_match_amount_direction_currency_and_allocation(amount, payload):
    assert _check(defaultdict(Decimal), amount, **payload)

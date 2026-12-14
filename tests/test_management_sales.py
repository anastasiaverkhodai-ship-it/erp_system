"""Arithmetic checks over signed, period-selected GL lines. No database access."""
from copy import deepcopy
from decimal import Decimal
from types import SimpleNamespace

import pytest

from app.services.management_analysis import ManagementError
from app.services.management_sales import _Dimensions, _positions, _project


def _line(i, amount, category="revenue"):
    return {"journal_entry_id": i + 100, "journal_line_id": i, "amount": amount, "category": category}


def _key(p=1, c=7):
    return _Dimensions(p, "Товар", c, "Покупець" if c else None, invoice_id=33, document_id=20)


def test_empty_period():
    assert _project([], {}, {}) == {"products": [], "customers": [], "sources": [], "warnings": []}


def test_gross_vat_return_correction_restoration_and_reversal_are_signed_once():
    rows = [_line(1, "120.00"), _line(2, "-20.00"), _line(3, "-60.00"), _line(4, "10.00"),
            _line(5, "56.05", "cogs"), _line(6, "-28.02", "cogs"),
            _line(7, "-10.00"), _line(8, "10.00")]
    initial = deepcopy(rows)
    report = _project(rows, {101+i: _key() for i in range(8)}, {5: _key(), 6: _key()})
    assert rows == initial and not report["warnings"]
    for key in ("products", "customers"):
        group, = report[key]
        assert group["line_ids"] == list(range(1, 9))
        assert group["revenue"] == "50.00" and group["cost"] == "28.03"
        assert group["gross_profit"] == "21.97" and group["margin_pct"] == "43.94"
    assert report["sources"] == [dict(journal_line_id=i, product_id=1, customer_id=7,
                                      invoice_id=33, document_id=20) for i in range(1, 9)]


@pytest.mark.parametrize("revenue,cost,expected", [
    ("0.00", "12.00", None), ("-3.00", "-2.00", None), ("40.00", "41.00", "-2.50"),
    ("8.00", "2.01", "74.88"), ("1000000000000000.00", "999999999999999.99", "0.00"),
])
def test_percent_over_revenue_not_cost_with_half_up_rounding(revenue, cost, expected):
    report = _project([_line(1, revenue), _line(2, cost, "cogs")], {101: _key()}, {2: _key()})
    assert report["products"][0]["margin_pct"] == report["customers"][0]["margin_pct"] == expected


def test_duplicate_names_do_not_merge_ids_and_ratios_use_aggregated_amounts():
    lines = [_line(1, "30.00"), _line(2, "70.00"), _line(3, "25.00", "cogs"), _line(4, "42.00", "cogs")]
    report = _project(lines, {101: _key(2), 102: _key()}, {3: _key(2), 4: _key()})
    assert [row["id"] for row in report["products"]] == [1, 2]
    assert [row["margin_pct"] for row in report["products"]] == ["40.00", "16.67"]
    customer, = report["customers"]
    assert customer["margin_pct"] == "33.00"
    assert sum(Decimal(row["gross_profit"]) for row in report["products"]) == Decimal(customer["gross_profit"])


def test_unknown_buyer_does_not_hide_product_or_lose_cogs():
    result = _project([_line(1, "80.00"), _line(2, "60.00", "cogs")], {101: _key()}, {2: _key(c=None)})
    assert result["warnings"]
    assert result["products"][0]["margin_pct"] == "25.00"
    assert [r["id"] for r in result["customers"]] == [7, None]
    assert [r["margin_pct"] for r in result["customers"]] == [None, None]
    assert [r["gross_profit"] for r in result["customers"]] == ["80.00", "-60.00"]


def test_unlinked_expenses_suppress_incomplete_margin_even_if_another_cost_is_known():
    lines = [_line(1, "100.00"), _line(2, "60.00", "cogs"), _line(3, "10.00", "cogs")]
    report = _project(lines, {101: _key()}, {2: _key()})
    for key in ("products", "customers"):
        assert report[key][0]["margin_pct"] is None
        assert report[key][-1]["id"] is None and report[key][-1]["line_ids"] == [3]
        assert sum(Decimal(row["gross_profit"]) for row in report[key]) == Decimal(30)


def test_no_recorded_cogs_is_not_a_confirmed_one_hundred_percent_margin():
    data = _project([_line(1, "120.00")], {101: _key()}, {})
    assert data["products"][0]["margin_pct"] is None


def test_repeated_line_fails_before_double_counting():
    with pytest.raises(ManagementError, match="Повтор"):
        _project([_line(1, "1.23"), _line(1, "1.23")], {}, {})


def test_non_cent_amount_is_not_rounded_into_the_report():
    with pytest.raises(ManagementError, match="точність"):
        _project([_line(1, "1.234")], {}, {})


def test_rule_position_identifies_equal_cost_items_after_total_and_per_line_rules():
    first = SimpleNamespace(cost_amount=Decimal("3.00"), product_id=1)
    second = SimpleNamespace(cost_amount=Decimal("3.00"), product_id=2)
    rules = [SimpleNamespace(amount_source="document_total", side="debit", account_id=10),
             SimpleNamespace(amount_source="line_total", side="credit", account_id=11),
             SimpleNamespace(amount_source="inventory_cost", side="debit", account_id=12),
             SimpleNamespace(amount_source="inventory_cost", side="credit", account_id=13)]
    assert _positions([first, second], rules) == {4: (12, first), 5: (12, second)}

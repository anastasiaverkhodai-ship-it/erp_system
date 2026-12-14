"""Warehouse balances and movements, independent of the database."""
from datetime import date, timedelta
from decimal import Decimal as D
from types import SimpleNamespace as Record

import pytest
from sqlalchemy.dialects import postgresql

from app.schemas.reports import Report
from app.services.management_analysis import ManagementError
from app.services.reports_stock import (
    AverageDelta, FifoDelta, Landed, _Move, _build, _correction, _history, _physical,
)

DAY = date(2026, 8, 2)
KEY = (5, 6)
ITEMS = {KEY: dict(product="Картон", warehouse="Основний", unit="кг")}


def _request(kind="stock", **filters):
    return Report(kind=kind, start=DAY, end=DAY, **filters)


def _records(kind="receipt", *, reverse=False, lot=None, cost=None, avg=None,
             trade=None, restore=None, transfer=None, layer=None, opening=None,
             mirror=None, cancelled=None):
    line = Record(id=2, product_id=5, warehouse_id=6, quantity=D(3), price=D(999))
    doc = Record(id=1, number="С-01", document_date=DAY, document_type=kind,
                 status="reversed" if reverse else "posted")
    signed = -line.quantity if kind == "issue" else line.quantity
    movement = Record(id=3, movement_date=DAY, quantity=-signed if reverse else signed,
                      movement_type="reversal" if reverse else kind)
    return (movement, Record(id=5), Record(id=6), doc, line, lot, cost, avg,
            trade, restore, transfer, layer, opening, mirror, cancelled)


def _lot():
    return Record(id=7, source_document_id=1, original_quantity=D(3), remaining_quantity=D(1),
                  product_id=5, warehouse_id=6, unit_cost=D("22.1155"))


def _cost(method="fifo"):
    return Record(id=9, document_id=1, quantity=D(3), valuation_method=method,
                  valuation_amount=D("60.01234567"), cost_amount=D("60.01"))


def _avg(qty, amount):
    return Record(id=4, document_id=1, product_id=5, warehouse_id=6,
                  quantity_delta=D(qty), value_delta=D(amount))


def test_history_query_contains_tenant_and_cutoff():
    sql = str(_history(44, _request(product_id=5, warehouse_id=6)).compile(
        dialect=postgresql.dialect(), compile_kwargs={"literal_binds": True}))
    for clause in ("stock_ledger.company_id = 44", "stock_ledger.movement_date <= '2026-08-02'",
                   "stock_ledger.product_id = 5", "stock_ledger.warehouse_id = 6",
                   "inventory_cost_entries.company_id = 44", "stock_lots.company_id = 44"):
        assert clause in sql


def test_receipt_historical_fifo_and_mirror_ignore_current_quantity():
    receipt, reverse = [_physical(_records(lot=_lot(), opening=42, reverse=r)) for r in (False, True)]
    assert receipt.value == D("66.3465") == -reverse.value
    assert receipt.details["Введення залишків"] == "42"
    assert receipt.quantity == -reverse.quantity
    assert receipt.issued_cost == reverse.issued_cost == 0


@pytest.mark.parametrize("reverse", [False, True])
def test_issue_preserves_exact_cost_and_journal_rounding(reverse):
    sign = -1 if reverse else 1
    movement = _physical(_records("issue", cost=_cost(), reverse=reverse))
    assert movement.issued_cost == -movement.value == sign * D("60.01234567")
    assert D(movement.details["Проведена собівартість, грн"]) == sign * D("60.01")


def test_sales_return_uses_restored_value_and_not_rounded_lot():
    trade = Record(id=20, direction="sale", return_document_id=1, returned_quantity=D(3),
                   product_id=5, return_warehouse_id=6)
    restore = Record(id=21, restored_quantity=D(3), restored_valuation_amount=D("66.34649990"),
                     valuation_method="fifo")
    movement = _physical(_records(lot=_lot(), trade=trade, restore=restore))
    assert movement.value == D("66.34649990")
    assert _physical(_records(lot=_lot(), trade=trade)).value is None
    assert _physical(_records(lot=_lot(), trade=trade, restore=restore, cancelled=22)).value is None
    mirror = _records(lot=_lot(), trade=trade, restore=restore, reverse=True, mirror=DAY, cancelled=22)
    mirror[3].status = "posted"
    assert _physical(mirror).value == -movement.value
    with pytest.raises(ManagementError):
        _physical(_records(lot=_lot(), trade=trade, restore=restore, reverse=True))


def test_purchase_return_never_uses_sale_price():
    trade = Record(id=20, direction="purchase", return_document_id=1, returned_quantity=D(3),
                   product_id=5, return_warehouse_id=6)
    movement = _physical(_records("issue", trade=trade, cost=_cost()))
    assert movement.value == D("-60.01234567")
    assert movement.operation == "Повернення постачальнику"


def test_transfer_keeps_exact_ma_amount_on_both_sides():
    cost = _cost("weighted_average_moving")
    issue = Record(id=33, issue_document_id=1, quantity=D(3), product_id=5, source_warehouse_id=6)
    layer = Record(id=34, transfer_line_id=33, destination_receipt_document_id=1, quantity=D(3),
                   product_id=5, destination_warehouse_id=6, valuation_method=cost.valuation_method,
                   valuation_amount=cost.valuation_amount)
    outgoing = _physical(_records("issue", cost=cost, transfer=issue, avg=_avg(-3, -cost.valuation_amount)))
    incoming = _physical(_records(layer=layer, avg=_avg(3, cost.valuation_amount)))
    assert outgoing.value + incoming.value == 0
    assert outgoing.details["Рядок переміщення"] == incoming.details["Рядок переміщення"] == "33"


@pytest.mark.parametrize("bad", [
    _records("issue", cost=_cost("weighted_average_moving"), avg=_avg(-3, -60)),
    _records("issue", cost=_cost(), avg=_avg(-3, "-60.01234567")),
    _records(avg=_avg(3, -33)), _records(avg=_avg(4, 33)),
])
def test_conflicting_costs_fail(bad):
    with pytest.raises(ManagementError):
        _physical(bad)


@pytest.mark.parametrize("reverse", [False, True])
@pytest.mark.parametrize("target", ["issued", "on_hand"])
def test_valuation_only_allocations_no_double_count(reverse, target):
    base = dict(id=14, recognition_date=DAY, reversal_of_id=12 if reverse else None)
    a, b = (D(35), D(30)) if reverse else (D(30), D(35))
    extra = dict(currency_code="UAH", purchase_value_correction_allocation_event_id=7)
    for event in (
        FifoDelta(**base, **extra, stock_lot_id=17, destination_kind=target,
                  original_base_amount=D(30), corrected_base_amount=D(35)),
        AverageDelta(**base, **extra, effect_kind=target,
                     original_valuation_amount=a, corrected_valuation_amount=b),
        Landed(**base, destination_kind=target, amount=D(5), journal_entry_id=9),
    ):
        move = _correction(event, KEY)
        assert move.quantity == 0
        assert move.value == (b - a if target == "on_hand" else 0)
        assert move.issued_cost == (b - a if target == "issued" else 0)


def test_period_cutoff_unknown_cost_and_reconciliation():
    opening = _Move(DAY - timedelta(days=1), KEY, "Прихід", "A", D(9), D(90), D(0), {})
    issue = _physical(_records("issue"))
    result = _build(_request(), ITEMS, [opening, issue], {KEY: D(4)})
    only, = result["rows"]
    assert only["values"] == dict(ITEMS[KEY], opening="9.0000", received="0.0000", issued="3.0000",
                                  closing="6.0000", unit_cost=None, value=None)
    assert len(result["warnings"]) == 2
    assert [m["value"] for m in result["metrics"]] == ["90.00", "0.00", None, None]
    movements = _build(_request("movements"), ITEMS, [opening, issue], {KEY: D(6)})
    only, = movements["rows"]
    assert only["values"]["quantity"] == "-3.0000"
    assert only["values"]["value"] is None
    assert len(movements["warnings"]) == 1


def test_rounding_only_at_end_and_stable_units():
    moves = [_Move(DAY, KEY, "Прихід", "A", D("0.001"), D("0.004"), D(0), {}) for _ in range(3)]
    result = _build(_request(), ITEMS, moves, {})
    only, = result["rows"]
    assert only["values"]["value"] == "0.01"
    assert only["values"]["unit_cost"] == "4.00"
    assert result["metrics"][-1]["value"] == "0.01"
    assert not result["warnings"]

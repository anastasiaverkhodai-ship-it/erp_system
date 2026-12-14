"""Run against the isolated migrated company fixture as erp_user."""
from datetime import date
from decimal import Decimal as D
from uuid import uuid4

import pytest
from sqlalchemy import func, select

from reports_fixtures import (  # noqa: F401
    _fx_runtime, _management_runtime, _profit_runtime, _reports_runtime, _treasury_runtime, reports_db,
)
from test_profit_tax_ledger_postgresql import seed_profit_company

from app.models.company import Company
from app.models.document import Document
from app.models.document_line import DocumentLine
from app.models.inventory_cost_entry import InventoryCostEntry
from app.models.moving_average_movement import MovingAverageMovement
from app.models.product import Product
from app.models.stock_balance import StockBalance
from app.models.stock_ledger import StockLedger
from app.models.stock_lot import StockLot
from app.models.warehouse import Warehouse
from app.schemas.reports import Report
from app.services.management_analysis import ManagementError
from app.services.reports_stock import stock_report


pytestmark = pytest.mark.asyncio
BEFORE = date(2026, 8, 31)
START = date(2026, 9, 1)
END = date(2026, 9, 30)
AFTER = date(2026, 10, 1)
MA = "weighted_average_moving"


async def _save(db, obj):
    db.add(obj)
    await db.flush()
    return obj


async def _item(db, company):
    warehouse = await _save(db, Warehouse(company_id=company.id, name="Склад"))
    product = await _save(db, Product(company_id=company.id, name="Дошка", sku="SKU", base_uom_code="м"))
    return dict(company_id=company.id, warehouse_id=warehouse.id, product_id=product.id)


async def _post(db, item, actor, day, qty, *, reverse=None, kind=None):
    kind = kind or ("receipt" if qty > 0 else "issue")
    doc = await _save(db, Document(company_id=item["company_id"], document_type=kind, created_by=actor.id,
                                    document_date=day, number=uuid4().hex,
                                    status="reversed" if reverse else "posted"))
    line = await _save(db, DocumentLine(document_id=doc.id, product_id=item["product_id"],
                                        warehouse_id=item["warehouse_id"], quantity=D(abs(qty)),
                                        price=D("10.1111") if qty > 0 else D(999)))
    basis = dict(**item, document_id=doc.id, document_line_id=line.id)
    await _save(db, StockLedger(**basis, movement_date=day, quantity=D(qty), movement_type=kind))
    if reverse:
        await _save(db, StockLedger(**basis, movement_date=reverse, quantity=D(-qty), movement_type="reversal"))
    return basis


async def _issue_cost(db, basis, method, amount):
    await _save(db, InventoryCostEntry(company_id=basis["company_id"], document_id=basis["document_id"],
                                       document_line_id=basis["document_line_id"], valuation_method=method,
                                       quantity=D(2), unit_cost=amount / 2, valuation_amount=amount,
                                       cost_amount=amount.quantize(D("0.01"))))


async def _fifo(db, company, user):
    item = await _item(db, company)
    received = await _post(db, item, user, BEFORE, 5)
    await _save(db, StockLot(**item, source_document_id=received["document_id"],
                              source_document_line_id=received["document_line_id"], received_date=BEFORE,
                              original_quantity=D(5), remaining_quantity=D(3), unit_cost=D("10.1111")))
    issued = await _post(db, item, user, START, -2, reverse=AFTER)
    await _issue_cost(db, issued, "fifo", D("20.2222"))
    other = await _post(db, item, user, END, -2)
    await _issue_cost(db, other, "fifo", D("20.2222"))
    await _save(db, StockBalance(**item, quantity=D(3)))
    return item


async def test_fifo_history_future_reversal_cross_company_and_no_edits(reports_db):
    db = reports_db
    company, user = await seed_profit_company(db)
    item = await _fifo(db, company, user)
    other, actor = await seed_profit_company(db)
    foreign = await _fifo(db, other, actor)
    db.expunge_all()
    count = select(func.count()).select_from(StockLedger).where(StockLedger.company_id == company.id)
    assert await db.scalar(count) == 4

    async def read(kind, start=START, end=END, **filters):
        return await stock_report(db, company.id, Report(kind=kind, start=start, end=end, **filters))

    result = await read("stock")
    only, = result["rows"]
    assert only["values"] == dict(product="Дошка · SKU", warehouse="Склад", unit="м", opening="5.0000",
                                  received="0.0000", issued="4.0000", closing="1.0000",
                                  unit_cost="10.11", value="10.11")
    assert [m["value"] for m in result["metrics"]] == ["50.56", "0.00", "40.44", "10.11"]
    assert not result["warnings"]
    assert result == await read("stock", product_id=item["product_id"], warehouse_id=item["warehouse_id"])
    for key in ("product_id", "warehouse_id"):
        assert not (await read("stock", **{key: foreign[key]}))["rows"]
    movements = await read("movements")
    assert [r["values"]["date"] for r in movements["rows"]] == [START.isoformat(), END.isoformat()]
    assert all(r["values"]["value"] == "-20.22" for r in movements["rows"])
    later = await read("movements", AFTER, AFTER)
    reverse, = later["rows"]
    assert reverse["values"]["quantity"] == "2.0000"
    assert reverse["values"]["issued_cost"] == "-20.22"
    assert not later["warnings"]
    last = await read("stock", AFTER, AFTER)
    assert last["rows"][0]["values"]["value"] == "30.33"
    assert not db.new and not db.dirty and not db.deleted
    assert await db.scalar(count) == 4


@pytest.mark.parametrize("conflict", [False, True])
async def test_exact_moving_average_with_independent_issue_source(reports_db, conflict):
    db = reports_db
    _, user = await seed_profit_company(db)
    company = await _save(db, Company(name=uuid4().hex, inventory_valuation_method=MA))
    item = await _item(db, company)
    received = await _post(db, item, user, START, 5)
    await _save(db, MovingAverageMovement(**received, movement_type="receipt", movement_date=START,
                quantity_delta=D(5), value_delta=D("50.5555"), unit_cost=D("10.1111"),
                balance_quantity_after=D(5), balance_value_after=D("50.5555"),
                average_unit_cost_after=D("10.1111")))
    issued = await _post(db, item, user, END, -2)
    await _save(db, MovingAverageMovement(**issued, movement_type="issue", movement_date=END,
                quantity_delta=D(-2), value_delta=D("-20.2222"), unit_cost=D("10.1111"),
                balance_quantity_after=D(3), balance_value_after=D("30.3333"),
                average_unit_cost_after=D("10.1111")))
    await _issue_cost(db, issued, MA, D("20.2223" if conflict else "20.2222"))
    db.expunge_all()
    spec = Report(kind="movements", start=START, end=END)
    if conflict:
        with pytest.raises(ManagementError):
            await stock_report(db, company.id, spec)
        return
    result = await stock_report(db, company.id, spec)
    assert [r["details"]["Точна зміна вартості, грн"] for r in result["rows"]] == [
        "50.55550000", "-20.22220000"]
    assert [m["value"] for m in result["metrics"]] == ["0.00", "50.56", "20.22", "30.33"]
    assert not result["warnings"]


async def test_stock_adjustment_lacks_historical_value_and_invalid_quantity_control(reports_db):
    db = reports_db
    company, user = await seed_profit_company(db)
    item = await _item(db, company)
    await _post(db, item, user, START, 4, kind="adjustment")
    await _save(db, StockBalance(**item, quantity=D(1)))
    result = await stock_report(db, company.id, Report(kind="stock", start=END, end=END))
    only, = result["rows"]
    assert only["values"]["opening"] == only["values"]["closing"] == "4.0000"
    assert only["values"]["value"] is result["metrics"][-1]["value"] is None
    assert len(result["warnings"]) == 2


async def test_sales_return_cost_is_mirrored_without_changing_receipt_status(reports_db):
    from app.models.sales_return_cost_restoration_event import SalesReturnCostRestorationEvent as Restoration
    from app.models.trade_return_event import TradeReturnEvent as Return
    from test_management_sales_postgresql import _sale, _return, LATER

    db = reports_db
    company, actor = await seed_profit_company(db)
    *_, sale, shipment, basis = await _sale(db, company, actor)
    await _return(db, company, actor, sale, shipment, basis)
    original = await db.scalar(select(Return).where(Return.company_id == company.id))
    cost = await db.scalar(select(Restoration).where(Restoration.company_id == company.id))
    source = dict(company_id=company.id, document_id=original.return_document_id,
                  document_line_id=original.return_document_line_id, product_id=original.product_id,
                  warehouse_id=original.return_warehouse_id)
    await _save(db, StockLedger(**source, movement_date=LATER, quantity=D(1), movement_type="receipt"))
    await _save(db, Return(
        company_id=company.id, direction="sale", original_fulfillment_id=shipment.fulfillment_id,
        original_trade_document_id=shipment.trade_document_id, original_trade_document_line_id=shipment.trade_document_line_id,
        original_fulfillment_line_id=shipment.id, product_id=shipment.product_id,
        return_document_id=original.return_document_id, return_document_type="receipt",
        return_document_line_id=original.return_document_line_id, return_warehouse_id=shipment.warehouse_id,
        return_date=START, returned_quantity=D(1), reversal_of_id=original.id, created_by=actor.id))
    await _save(db, Restoration(
        company_id=company.id, trade_return_event_id=original.id, inventory_cost_entry_id=basis.id,
        restoration_date=START, valuation_method="fifo", restored_quantity=D(1), restored_cost_amount=D(30),
        restored_valuation_amount=D(30), aggregate_historical_unit_cost=D(30), reversal_of_id=cost.id,
        created_by=actor.id))
    await _save(db, StockLedger(**source, movement_date=START, quantity=D(-1), movement_type="reversal"))
    db.expunge_all()
    early = await stock_report(db, company.id, Report(kind="stock", start=LATER, end=LATER))
    assert early["rows"][0]["values"]["value"] == "30.00"
    result = await stock_report(db, company.id, Report(kind="movements", start=LATER, end=START))
    assert [r["values"]["value"] for r in result["rows"]] == ["30.00", "-30.00"]
    assert result["metrics"][-1]["value"] == "0.00"
    assert not result["warnings"]

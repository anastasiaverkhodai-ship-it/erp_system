"""Private PostgreSQL. Reconstruct history without modifying a source or netting unrelated credits."""
from datetime import date, datetime, time, timedelta, timezone
from decimal import Decimal as D
from uuid import uuid4

import pytest
from sqlalchemy import func, select

from app.models.counterparty import Counterparty
from app.models.counterparty_open_item import CounterpartyOpenItem as Item
from app.models.document import Document
from app.models.document_line import DocumentLine
from app.models.invoice_fulfillment_allocation import InvoiceFulfillmentAllocation
from app.models.payment import Payment
from app.models.payment_settlement_allocation import PaymentSettlementAllocation as Settlement
from app.models.product import Product
from app.models.purchase_return_recognition_event import PurchaseReturnRecognitionEvent
from app.models.trade_document import TradeDocument
from app.models.trade_document_line import TradeDocumentLine
from app.models.trade_fulfillment import TradeFulfillment
from app.models.trade_fulfillment_line import TradeFulfillmentLine
from app.models.trade_return_event import TradeReturnEvent
from app.models.trade_value_correction_event import TradeValueCorrectionEvent as Correction
from app.models.warehouse import Warehouse
from app.schemas.opening_balance import OpeningBalanceCreate
from app.schemas.reports import Report
from app.services.management_analysis import ManagementError
from app.services.opening_balance_service import create_opening_balance, post_opening_balance
from app.services.reports_debt import debt_report
from fx_fixtures import fx_feed
from reports_fixtures import (_profit_runtime, _management_runtime, _treasury_runtime, _fx_runtime,
                              _reports_runtime, reports_db)
from test_fx_postgresql import END, FIRST, NEXT, book, client_for, operation, seed_fx
from test_management_sales_postgresql import DAY, LATER, _return, _sale, _save
from test_profit_tax_ledger_postgresql import _account, _open_month, seed_profit_company


pytestmark = pytest.mark.asyncio
NEXT_DAY = DAY + timedelta(days=1)


def _stamp(day):
    return datetime.combine(day, time(10, 0), tzinfo=timezone.utc)


async def _view(db, c, end=DAY, kind="aging", start=None, **filters):
    return await debt_report(db, c.id, Report(kind=kind, start=start or end, end=end, **filters))


async def _bill(db, c, u, purchase=False, cancel=False):
    party = await _save(db, Counterparty(company_id=c.id, name=f"Партнер {c.id}", counterparty_type="both"))
    source = dict(company_id=c.id, counterparty_id=party.id, document_date=DAY, currency_code="UAH")
    state = dict(status="cancelled", cancelled_at=_stamp(LATER)) if cancel else dict(status="confirmed")
    invoice = await _save(db, TradeDocument(**source, **state, number="INV-1", kind="invoice", created_by=u.id,
                                            direction="purchase" if purchase else "sale"))
    return await _save(db, Item(**source, trade_document_id=invoice.id, due_date=DAY, original_amount=D("100.01"),
                                status="cancelled" if cancel else "open",
                                item_type="payable" if purchase else "receivable"))


@pytest.mark.parametrize("purchase", [False, True])
async def test_partial_allocation_and_unapplied_cash_then_reversal(reports_db, purchase):
    db = reports_db
    c, u = await seed_profit_company(db)
    other, owner = await seed_profit_company(db)
    foreign = await _bill(db, other, owner)
    item = await _bill(db, c, u, purchase=purchase)
    common = dict(company_id=c.id, counterparty_id=item.counterparty_id,
                  direction="outgoing" if purchase else "incoming", created_by=u.id)
    pay = await _save(db, Payment(**common, number="P-1", payment_date=NEXT_DAY, amount=D("50"),
                                  status="cancelled", confirmed_at=_stamp(NEXT_DAY), cancelled_at=_stamp(LATER),
                                  cancelled_by=u.id))
    await _save(db, Payment(**common, number="draft", payment_date=DAY, amount=D("9999"), status="draft"))
    await _save(db, Settlement(company_id=c.id, payment_id=pay.id, open_item_id=item.id, amount=D("40.01"),
                               created_by=u.id, created_at=_stamp(NEXT_DAY), status="reversed",
                               reversed_at=_stamp(LATER), reversed_by=u.id))
    assert not (await _view(db, c, counterparty_id=foreign.counterparty_id))["rows"]
    assert not (await _view(db, c, side="customer" if purchase else "supplier"))["rows"]
    beginning = await _view(db, c)
    assert beginning["rows"][0]["values"]["balance"] == "100.01"
    assert beginning["rows"][0]["values"]["days"] == "0"
    statement = await _view(db, c, NEXT_DAY, "statement")
    payment, allocation = [r["values"] for r in statement["rows"]]
    assert payment["opening"] == "100.01" and payment["decrease"] == "50.00"
    assert payment["closing"] == allocation["closing"] == "50.01"
    middle = await _view(db, c, NEXT_DAY)
    assert [r["values"]["balance"] for r in middle["rows"]] == ["60.00", "-9.99"]
    assert middle["metrics"][3 if purchase else 1]["value"] == "60.00"
    undone = await _view(db, c, LATER)
    only, = undone["rows"]
    assert only["values"]["balance"] == "100.01"
    assert undone == await _view(db, c, LATER)
    assert not db.new and not db.dirty and not db.deleted


async def test_value_change_and_recognized_return_follow_invoice_not_order(reports_db):
    db = reports_db
    c, u = await seed_profit_company(db)
    product, buyer, invoice, _, sale, shipment, basis = await _sale(db, c, u)
    await _save(db, Item(company_id=c.id, trade_document_id=invoice.id, counterparty_id=buyer.id,
                         item_type="receivable", document_date=DAY, due_date=NEXT_DAY, original_amount=D("100"),
                         currency_code="UAH"))
    line = await db.scalar(select(TradeDocumentLine.id).where(
        TradeDocumentLine.company_id == c.id, TradeDocumentLine.trade_document_id == invoice.id))
    await _save(db, Correction(company_id=c.id, direction="sale", trade_document_id=invoice.id,
                               trade_document_line_id=line, product_id=product.id, correction_date=NEXT_DAY,
                               original_gross_amount=D("100"), corrected_gross_amount=D("110.19"),
                               original_tax_amount=D(0), corrected_tax_amount=D(0), currency_code="UAH", created_by=u.id))
    before = await _view(db, c, NEXT_DAY)
    await _return(db, c, u, sale, shipment, basis)
    assert before == await _view(db, c, NEXT_DAY)
    assert before["rows"][0]["values"]["balance"] == "110.19"
    view = await _view(db, c, LATER, "statement", DAY)
    assert [r["values"]["closing"] for r in view["rows"]] == ["100.00", "110.19", "60.19"]
    assert (await _view(db, c, LATER))["rows"][0]["values"]["balance"] == "60.19"
    assert await db.scalar(select(func.count()).select_from(Correction).where(Correction.company_id == c.id)) == 1


async def test_cancelled_on_date_and_before(reports_db):
    db = reports_db
    c, u = await seed_profit_company(db)
    await _bill(db, c, u, cancel=True)
    assert (await _view(db, c, NEXT_DAY))["rows"][0]["values"]["balance"] == "100.01"
    assert not (await _view(db, c, LATER))["rows"]
    only, = (await _view(db, c, LATER, "statement"))["rows"]
    assert only["values"]["closing"] == "0.00" and only["values"]["decrease"] == "100.01"


async def test_opening_only_after_posting_with_original_due_date(reports_db):
    db = reports_db
    c, u = await seed_profit_company(db)
    party = await _save(db, Counterparty(company_id=c.id, name="Початковий борг"))
    await _open_month(db, c.id, NEXT_DAY)
    dr, cr = await _account(db, c.id, "361"), await _account(db, c.id, "44")
    opening = await create_opening_balance(db, c.id, u.id, OpeningBalanceCreate(
        request_key=uuid4().hex, opening_date=NEXT_DAY, lines=[
            dict(account_id=dr.id, debit="51.30"), dict(account_id=cr.id, credit="51.30")]))
    await _save(db, Item(company_id=c.id, opening_balance_id=opening.id, opening_reference="ВХ-1",
                         counterparty_id=party.id, item_type="receivable", document_date=DAY,
                         due_date=DAY, currency_code="UAH", original_amount=D("51.30")))
    assert not (await _view(db, c, NEXT_DAY))["rows"]
    await post_opening_balance(db, c.id, opening.id)
    assert not (await _view(db, c, DAY))["rows"]
    only, = (await _view(db, c, NEXT_DAY))["rows"]
    assert only["values"]["balance"] == "51.30" and only["values"]["days"] == "1"


@pytest.mark.parametrize("currency,amount", [("EUR", "25.00"), ("UAH", "100.02")])
async def test_inconsistent_settlement_stops_projection(reports_db, currency, amount):
    db = reports_db
    c, u = await seed_profit_company(db)
    item = await _bill(db, c, u)
    pay = await _save(db, Payment(company_id=c.id, counterparty_id=item.counterparty_id, created_by=u.id,
                                  number="P-1", direction="incoming", payment_date=DAY, amount=D(amount),
                                  currency_code=currency, status="confirmed", confirmed_at=_stamp(DAY)))
    await _save(db, Settlement(company_id=c.id, payment_id=pay.id, open_item_id=item.id,
                               amount=D(amount), created_by=u.id, created_at=_stamp(DAY), status="active"))
    with pytest.raises(ManagementError):
        await _view(db, c)


async def test_fx_foreign_units_are_isolated_and_settlement_has_no_implicit_due_date(reports_db, fx_feed):
    db = reports_db
    c, u, bank, _, party, revenue = await seed_fx(db)
    async with client_for(db, c, u) as client:
        sale, _ = await book(client, operation("receivable", account_id=revenue.id,
                                               counterparty_id=party.id, amount="100.00"))
        pay, _ = await book(client, operation("settle", END, amount="35.01", debt_id=sale["id"], bank_id=bank.id))
        await book(client, operation("reverse", NEXT, event_id=pay["id"]))
    end = date.fromisoformat(END)
    result = await _view(db, c, end, counterparty_id=party.id)
    only, = result["rows"]
    assert only["values"]["currency"] == "USD" and only["values"]["balance"] == "64.99"
    assert only["values"]["days"] is None and only["values"]["due"] is None
    assert all(m["value"] == "0.00" for m in result["metrics"])
    view = await _view(db, c, date.fromisoformat(NEXT), "statement", date.fromisoformat(FIRST))
    assert [r["values"]["closing"] for r in view["rows"]] == ["100.00", "64.99", "100.00"]


async def test_supplier_return_and_reversal_use_commercial_gross_not_inventory_base(reports_db):
    db = reports_db
    c, u = await seed_profit_company(db)
    item = await _bill(db, c, u, purchase=True)
    common = dict(company_id=c.id, created_by=u.id)
    product = await _save(db, Product(company_id=c.id, sku="RET", name="Покупка"))
    warehouse = await _save(db, Warehouse(company_id=c.id, name="Склад"))
    order = await _save(db, TradeDocument(**common, kind="order", direction="purchase", number="O-1",
                                          counterparty_id=item.counterparty_id, document_date=DAY, status="fulfilled"))
    unit = dict(product_id=product.id, warehouse_id=warehouse.id, quantity=D(1))
    terms = dict(**unit, company_id=c.id, line_number=1, unit_price=D("100.01"),
                 tax_rate_code="VAT20", tax_recognition_method="first_event", tax_price_mode="inclusive")
    ordered = await _save(db, TradeDocumentLine(**terms, trade_document_id=order.id))
    invoiced = await _save(db, TradeDocumentLine(**terms, trade_document_id=item.trade_document_id))
    receipt = await _save(db, Document(**common, document_type="receipt", number="R-1",
                                       document_date=DAY, status="posted"))
    received = await _save(db, DocumentLine(document_id=receipt.id, **unit, price=D("83.34")))
    fulfillment = await _save(db, TradeFulfillment(**common, trade_document_id=order.id,
                                                   warehouse_document_id=receipt.id, warehouse_document_type="receipt"))
    linked = await _save(db, TradeFulfillmentLine(
        company_id=c.id, fulfillment_id=fulfillment.id, trade_document_id=order.id, trade_document_line_id=ordered.id,
        warehouse_document_id=receipt.id, warehouse_document_line_id=received.id, **unit))
    allocation = await _save(db, InvoiceFulfillmentAllocation(
        **common, invoice_id=item.trade_document_id, invoice_line_id=invoiced.id, fulfillment_id=fulfillment.id,
        fulfillment_line_id=linked.id, order_id=order.id, order_line_id=ordered.id,
        product_id=product.id, quantity=D(1), status="active"))
    issue = await _save(db, Document(**common, document_type="issue", number="I-1",
                                     document_date=NEXT_DAY, status="posted"))
    issued = await _save(db, DocumentLine(document_id=issue.id, **unit, price=D("83.34")))
    returned = await _save(db, TradeReturnEvent(
        **common, direction="purchase", original_fulfillment_id=fulfillment.id,
        original_trade_document_id=order.id, original_trade_document_line_id=ordered.id,
        original_fulfillment_line_id=linked.id, product_id=product.id, return_document_id=issue.id,
        return_document_type="issue", return_document_line_id=issued.id, return_warehouse_id=warehouse.id,
        return_date=NEXT_DAY, returned_quantity=D(1)))
    fact = dict(**common, trade_return_event_id=returned.id, invoice_fulfillment_allocation_id=allocation.id,
                returned_quantity=D(1), returned_base_amount=D("83.34"), returned_gross_amount=D("100.01"),
                returned_tax_amount=D("16.67"), currency_code="UAH")
    original = await _save(db, PurchaseReturnRecognitionEvent(**fact, recognition_date=NEXT_DAY))
    await _save(db, PurchaseReturnRecognitionEvent(**fact, recognition_date=LATER, reversal_of_id=original.id))
    assert not (await _view(db, c, NEXT_DAY))["rows"]
    view = await _view(db, c, LATER, "statement", DAY)
    assert [r["values"]["closing"] for r in view["rows"]] == ["100.01", "0.00", "100.01"]
    assert (await _view(db, c, LATER))["metrics"][3]["value"] == "100.01"

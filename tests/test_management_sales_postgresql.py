"""Synthetic companies and posted GL rows, only in the private bootstrap database."""
from datetime import date
from decimal import Decimal as D

import pytest
from sqlalchemy import func, select

from management_fixtures import _profit_runtime, _management_runtime, management_db
from test_profit_tax_ledger_postgresql import _account, _open_month, post_pair, seed_profit_company
from app.models.accounting_rule import AccountingRule
from app.models.accounting_rule_line import AccountingRuleLine
from app.models.counterparty import Counterparty
from app.models.document import Document
from app.models.document_line import DocumentLine
from app.models.inventory_cost_entry import InventoryCostEntry
from app.models.invoice_fulfillment_allocation import InvoiceFulfillmentAllocation
from app.models.journal_entry import JournalEntry
from app.models.journal_entry_line import JournalEntryLine
from app.models.product import Product
from app.models.sales_recognition_event import SalesRecognitionEvent
from app.models.sales_return_cost_restoration_event import SalesReturnCostRestorationEvent
from app.models.sales_return_recognition_event import SalesReturnRecognitionEvent
from app.models.tax_calculation import TaxCalculation
from app.models.tax_recognition_event import TaxRecognitionEvent
from app.models.trade_document import TradeDocument
from app.models.trade_document_line import TradeDocumentLine
from app.models.trade_fulfillment import TradeFulfillment
from app.models.trade_fulfillment_line import TradeFulfillmentLine
from app.models.trade_return_event import TradeReturnEvent
from app.models.warehouse import Warehouse
from app.services.accounting_posting import post_journal_entry
from app.services.accounting_reversal import reverse_journal_entry
from app.services.management_ledger import ManagementLedgerError, read_management_ledger
from app.services.management_sales import read_management_sales


pytestmark = pytest.mark.asyncio
DAY = date(2026, 3, 5)
LATER = date(2026, 4, 17)


async def _save(db, item):
    db.add(item)
    await db.flush()
    return item


async def _post(db, company, user, when, debit, credit, amount, **sources):
    await _open_month(db, company.id, when)
    left = await _account(db, company.id, debit)
    right = await _account(db, company.id, credit)
    entry = await _save(db, JournalEntry(company_id=company.id, entry_date=when, created_by=user.id,
                                        status="draft", description="SYNTHETIC", **sources, lines=[
        JournalEntryLine(line_no=1, account_id=left.id, debit=D(amount), credit=D(0)),
        JournalEntryLine(line_no=2, account_id=right.id, credit=D(amount), debit=D(0)),
    ]))
    return await post_journal_entry(db, company.id, entry.id)


async def _sale(db, company, actor, *, vat=False, wrong_cost=False):
    cid = company.id
    party = await _save(db, Counterparty(company_id=cid, name=f"Покупець {cid}", counterparty_type="customer"))
    location = await _save(db, Warehouse(company_id=cid, name="Склад"))
    product = await _save(db, Product(company_id=cid, sku="SR-1", name=f"Товар {cid}"))
    common = dict(company_id=cid, created_by=actor.id)
    trade = dict(**common, counterparty_id=party.id, direction="sale", document_date=DAY)
    order = await _save(db, TradeDocument(**trade, number="O-1", kind="order", status="fulfilled"))
    invoice = await _save(db, TradeDocument(**trade, number="I-1", kind="invoice", status="confirmed"))
    item = dict(product_id=product.id, warehouse_id=location.id)
    detail = dict(company_id=cid, line_number=1, quantity=D(2), unit_price=D(50), **item)
    if vat:
        detail.update(tax_rate_code="VAT20", tax_recognition_method="first_event", tax_price_mode="exclusive")
    ordered = await _save(db, TradeDocumentLine(**detail, trade_document_id=order.id))
    sold = await _save(db, TradeDocumentLine(**detail, trade_document_id=invoice.id))
    rule = await _save(db, AccountingRule(company_id=cid, name="Відвантаження", code="ISSUE",
                                         document_type="issue", lines=[
        AccountingRuleLine(line_no=1, account_id=(await _account(db, cid, "902")).id,
                           side="debit", amount_source="inventory_cost"),
        AccountingRuleLine(line_no=2, account_id=(await _account(db, cid, "281")).id,
                           side="credit", amount_source="inventory_cost"),
    ]))
    issue = await _save(db, Document(**common, accounting_rule_id=rule.id, number="D-1", document_type="issue",
                                    document_date=DAY, status="posted"))
    issued = await _save(db, DocumentLine(document_id=issue.id, **item, quantity=D(2), price=D(999)))
    basis = await _save(db, InventoryCostEntry(company_id=cid, document_id=issue.id, document_line_id=issued.id,
                                             valuation_method="fifo", quantity=D(2), unit_cost=D(30),
                                             valuation_amount=D(60), cost_amount=D(60)))
    dispatch = await _save(db, TradeFulfillment(**common, trade_document_id=order.id,
                                               warehouse_document_id=issue.id, warehouse_document_type="issue"))
    shipment = await _save(db, TradeFulfillmentLine(
        company_id=cid, fulfillment_id=dispatch.id, trade_document_id=order.id, trade_document_line_id=ordered.id,
        warehouse_document_id=issue.id, warehouse_document_line_id=issued.id, **item, quantity=D(2)))
    allocation = await _save(db, InvoiceFulfillmentAllocation(
        **common, invoice_id=invoice.id, invoice_line_id=sold.id, fulfillment_id=dispatch.id,
        fulfillment_line_id=shipment.id, order_id=order.id, order_line_id=ordered.id,
        product_id=product.id, quantity=D(2), status="active"))
    event = dict(**common, invoice_fulfillment_allocation_id=allocation.id, recognition_date=DAY, currency_code="UAH")
    gross = D(120 if vat else 100)
    sale = await _save(db, SalesRecognitionEvent(**event, recognized_quantity=D(2),
                                                recognized_gross_amount=gross, recognized_tax_amount=gross-D(100)))
    await _post(db, company, actor, DAY, "361", "702", gross, sales_recognition_event_id=sale.id)
    await _post(db, company, actor, DAY, "902", "281", 61 if wrong_cost else 60,
                document_id=issue.id, accounting_rule_id=rule.id)
    if vat:
        calculation = await _save(db, TaxCalculation(
            company_id=cid, trade_document_id=invoice.id, trade_document_line_id=sold.id, product_id=product.id,
            tax_type="vat", direction="output", tax_rate_code="VAT20", tax_rate=D(".20"), treatment="taxable",
            recognition_method="first_event", taxable_base=D(100), tax_amount=D(20),
            currency_code="UAH", calculation_date=DAY))
        recognition = await _save(db, TaxRecognitionEvent(
            **event, tax_calculation_id=calculation.id, recognized_taxable_base=D(100), recognized_tax_amount=D(20)))
        with pytest.raises(ManagementLedgerError, match="ПДВ"):
            await _report(db, company)
        await _post(db, company, actor, DAY, "702", "641", 20, tax_recognition_event_id=recognition.id)
    return product, party, invoice, issue, sale, shipment, basis


async def _return(db, company, actor, sale, shipment, basis, *, posted_cost=30):
    common = dict(company_id=company.id, created_by=actor.id)
    receipt = await _save(db, Document(**common, document_type="receipt", number="R-1",
                                      document_date=LATER, status="posted"))
    received = await _save(db, DocumentLine(document_id=receipt.id, product_id=shipment.product_id,
                                           warehouse_id=shipment.warehouse_id, quantity=D(1), price=D(999)))
    returned = await _save(db, TradeReturnEvent(
        **common, direction="sale", original_fulfillment_id=shipment.fulfillment_id,
        original_trade_document_id=shipment.trade_document_id, original_trade_document_line_id=shipment.trade_document_line_id,
        original_fulfillment_line_id=shipment.id, product_id=shipment.product_id,
        return_document_id=receipt.id, return_document_type="receipt", return_document_line_id=received.id,
        return_warehouse_id=shipment.warehouse_id, return_date=LATER, returned_quantity=D(1)))
    recognized = await _save(db, SalesReturnRecognitionEvent(
        **common, trade_return_event_id=returned.id, sales_recognition_event_id=sale.id, recognition_date=LATER,
        returned_quantity=D(1), returned_gross_amount=D(50), returned_tax_amount=D(0), currency_code="UAH"))
    cost = await _save(db, SalesReturnCostRestorationEvent(
        **common, trade_return_event_id=returned.id, inventory_cost_entry_id=basis.id, restoration_date=LATER,
        valuation_method="fifo", restored_quantity=D(1), restored_cost_amount=D(30),
        restored_valuation_amount=D(30), aggregate_historical_unit_cost=D(30)))
    await _post(db, company, actor, LATER, "704", "361", 50, sales_return_recognition_event_id=recognized.id)
    await _post(db, company, actor, LATER, "281", "902", posted_cost, sales_return_cost_restoration_event_id=cost.id)


async def _report(db, company, start=DAY, end=DAY):
    ledger = await read_management_ledger(db, company_id=company.id, start=start, end=end)
    return await read_management_sales(db, company_id=company.id, lines=ledger["lines"])


async def test_sales_with_vat_reconcile_to_posted_gl_and_exclude_foreign_catalog(management_db):
    db = management_db
    company, actor = await seed_profit_company(db)
    other, owner = await seed_profit_company(db)
    product, buyer, invoice, issue, *_ = await _sale(db, company, actor, vat=True)
    await _sale(db, other, owner)
    await post_pair(db, company.id, actor.id, DAY, "361", "702", "900", draft=True)
    await post_pair(db, company.id, actor.id, DAY, "92", "631", "40.00")
    count = select(func.count()).select_from(JournalEntry)
    before = await db.scalar(count)
    data = await _report(db, company)
    assert not data["warnings"] and len(data["sources"]) == 3
    for key, obj in (("products", product), ("customers", buyer)):
        assert len(data[key]) == 1
        row = data[key][0]
        assert row["id"] == obj.id and row["name"] == obj.name
        assert (row["revenue"], row["cost"], row["gross_profit"], row["margin_pct"]) == (
            "100.00", "60.00", "40.00", "40.00")
        assert set(row["line_ids"]) == {item["journal_line_id"] for item in data["sources"]}
    assert {item["invoice_id"] for item in data["sources"]} == {invoice.id, None}
    assert {item["document_id"] for item in data["sources"]} == {issue.id}
    assert data == await _report(db, company)
    assert before == await db.scalar(count) and not db.new and not db.dirty and not db.deleted


async def test_cost_restoration_only_contributes_from_return_date(management_db):
    db = management_db
    company, actor = await seed_profit_company(db)
    *_, sale, shipment, basis = await _sale(db, company, actor)
    earlier = await _report(db, company)
    await _return(db, company, actor, sale, shipment, basis)
    assert earlier == await _report(db, company)
    returns = await _report(db, company, LATER, LATER)
    both = await _report(db, company, DAY, LATER)
    assert not returns["warnings"] and not both["warnings"]
    for key in ("products", "customers"):
        row = returns[key][0]
        assert (row["revenue"], row["cost"], row["gross_profit"], row["margin_pct"]) == (
            "-50.00", "-30.00", "-20.00", None)
        assert len(both[key]) == 1 and len(both[key][0]["line_ids"]) == 4
        assert both[key][0]["gross_profit"] == "20.00" and both[key][0]["margin_pct"] == "40.00"


async def test_unmatched_cogs_and_manual_reversal_preserve_all_amounts(management_db):
    db = management_db
    company, actor = await seed_profit_company(db)
    await _sale(db, company, actor, wrong_cost=True)
    manual = await post_pair(db, company.id, actor.id, DAY, "361", "702", "5.01")
    await reverse_journal_entry(db, company_id=company.id, journal_entry_id=manual.id,
                                reversal_date=DAY, reversed_by=actor.id)
    data = await _report(db, company)
    assert data["warnings"] and len(data["sources"]) == 4
    for key in ("products", "customers"):
        known, unbound = data[key]
        assert known["revenue"] == "100.00" and known["cost"] == "0.00"
        assert unbound["id"] is None and len(unbound["line_ids"]) == 3
        assert unbound["revenue"] == "0.00" and unbound["gross_profit"] == "-61.00"
        assert sum(D(x["gross_profit"]) for x in data[key]) == D("39.00")


async def test_mismatched_return_cost_keeps_ledger_amount_without_false_assignment(management_db):
    db = management_db
    company, actor = await seed_profit_company(db)
    *_, sale, shipment, basis = await _sale(db, company, actor)
    await _return(db, company, actor, sale, shipment, basis, posted_cost=31)
    report = await _report(db, company, DAY, LATER)
    assert report["warnings"]
    for key in ("products", "customers"):
        known, unbound = report[key]
        assert known["margin_pct"] is None
        assert unbound["cost"] == "-31.00" and unbound["id"] is None
        assert sum(D(x["gross_profit"]) for x in report[key]) == D("21.00")

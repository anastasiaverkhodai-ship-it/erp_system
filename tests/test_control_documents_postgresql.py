"""Exercise the existing stock posting and purchase APIs through the activated company policy."""
from decimal import Decimal as D
from uuid import uuid4

import pytest
from sqlalchemy import func, select

from app.models.accounting_rule import AccountingRule
from app.models.accounting_rule_line import AccountingRuleLine
from app.models.counterparty import Counterparty
from app.models.document import Document
from app.models.document_line import DocumentLine
from app.models.journal_entry import JournalEntry
from app.models.journal_entry_line import JournalEntryLine
from app.models.stock_balance import StockBalance
from app.models.stock_ledger import StockLedger
from app.models.stock_lot import StockLot
from app.models.trade_document import TradeDocument
from app.models.trade_document_line import TradeDocumentLine
from app.services.control_audit import history
from app.services.treasury import today
from control_fixtures import (  # noqa: F401
    _profit_runtime, _management_runtime, _treasury_runtime, _fx_runtime, _reports_runtime, _control_runtime, control_db,
)
from test_control_postgresql import act, seed_control
from test_profit_tax_ledger_postgresql import _account, _open_month
from test_profit_tax_postgresql import api
from test_reports_stock_postgresql import _item, _save


pytestmark = pytest.mark.asyncio
QTY, PRICE, TOTAL = D("3"), D("240.33"), D("720.99")


async def _receipt(db, c, author, linked):
    day = today()
    await _open_month(db, c.id, day)
    item = await _item(db, c)
    goods, creditors = await _account(db, c.id, "281"), await _account(db, c.id, "631")
    rule = await _save(db, AccountingRule(
        company_id=c.id, code="R-20", name="Надходження запасів", document_type="receipt",
        lines=[AccountingRuleLine(line_no=1, account_id=goods.id, side="debit", amount_source="document_total"),
               AccountingRuleLine(line_no=2, account_id=creditors.id, side="credit", amount_source="document_total")]))
    doc = await _save(db, Document(company_id=c.id, number=uuid4().hex, document_type="receipt",
                                   document_date=day, created_by=author.id, status="draft",
                                   accounting_rule_id=rule.id if linked else None))
    await _save(db, DocumentLine(document_id=doc.id, product_id=item["product_id"], warehouse_id=item["warehouse_id"],
                                 quantity=QTY, price=PRICE))
    await db.commit()
    return doc, item, goods, creditors, rule


async def _purchase(db, c, author):
    day = today()
    await _open_month(db, c.id, day)
    item = await _item(db, c)
    supplier = await _save(db, Counterparty(company_id=c.id, name="Тестовий постачальник", counterparty_type="supplier"))
    doc = await _save(db, TradeDocument(company_id=c.id, number=uuid4().hex, direction="purchase", kind="order",
                                        document_date=day, created_by=author.id, status="draft", currency_code="UAH",
                                        payment_term_days=14, counterparty_id=supplier.id))
    await _save(db, TradeDocumentLine(**item, trade_document_id=doc.id, line_number=1, quantity=QTY, unit_price=PRICE))
    await db.commit()
    return doc, item


async def _stock(db, item):
    qty = await db.scalar(select(StockBalance.quantity).filter_by(**item))
    moves = await db.scalar(select(func.count()).select_from(StockLedger).filter_by(**item))
    lots = await db.scalar(select(func.count()).select_from(StockLot).filter_by(**item))
    return qty, moves, lots


@pytest.mark.parametrize("linked", [True, False], ids=["rule_in_draft", "rule_at_posting"])
async def test_receipt_requires_control_then_posts_fifo_and_journal_once(control_db, linked):
    db = control_db
    c, author, reviewer, director = await seed_control(db)
    doc, item, goods, creditors, rule = await _receipt(db, c, author, linked)
    url = f"https://example.test/api/v1/companies/{c.id}/documents/{doc.id}/post"
    spec = dict(accounting_rule_id=rule.id)
    journal = select(JournalEntry).where(JournalEntry.company_id == c.id, JournalEntry.document_id == doc.id)
    async with api(db, c, director) as client:
        for step in (None, "submit"):
            if step:
                await act(db, c, author, "warehouse", doc.id, step)
            denied = await client.post(url, json=spec)
            assert denied.status_code == 409, denied.text[:240]
            await db.refresh(doc)
            assert doc.status == "draft" and doc.posted_at is None
            assert doc.accounting_rule_id == (rule.id if linked else None)
            assert await _stock(db, item) == (None, 0, 0)
            assert not (await db.scalars(journal)).all()
        await act(db, c, reviewer, "warehouse", doc.id, "approve")
        response = await client.post(url, json=spec)
        assert response.status_code == 200, response.text[:240]
        assert response.json()["status"] == "posted"
        assert (await client.post(url, json=spec)).status_code == 409
    await db.refresh(doc)
    assert doc.status == "posted" and doc.posted_at is not None
    assert doc.accounting_rule_id == rule.id
    assert await _stock(db, item) == (QTY, 1, 1)
    lot = await db.scalar(select(StockLot).filter_by(**item))
    assert lot.unit_cost * lot.remaining_quantity == TOTAL and lot.source_document_id == doc.id
    entry = (await db.scalars(journal)).one()
    assert entry.status == "posted" and entry.id == response.json()["journal_entry_id"]
    assert entry.accounting_rule_id == rule.id
    legs = (await db.execute(select(JournalEntryLine.account_id, JournalEntryLine.debit, JournalEntryLine.credit)
                             .where(JournalEntryLine.journal_entry_id == entry.id)
                             .order_by(JournalEntryLine.line_no))).all()
    assert legs == [(goods.id, TOTAL, D(0)), (creditors.id, D(0), TOTAL)]
    changes = await history(db, c.id, actor_id=director.id, entity="documents")
    assert any(e["entity_id"] == str(doc.id) and "status" in e["changed"] for e in changes)


async def test_confirm_purchase_order_requires_approval_and_never_books_a_receipt(control_db):
    db = control_db
    c, author, reviewer, director = await seed_control(db)
    order, item = await _purchase(db, c, author)
    url = f"https://example.test/api/v1/companies/{c.id}/trade-documents/{order.id}/confirm"
    journals = select(JournalEntry.id).where(JournalEntry.company_id == c.id).order_by(JournalEntry.id)
    before = (await db.scalars(journals)).all()
    async with api(db, c, director) as client:
        for step in (None, "submit"):
            if step:
                await act(db, c, author, "trade", order.id, step)
            res = await client.post(url)
            assert res.status_code == 409, res.text[:240]
            await db.refresh(order)
            assert order.status == "draft" and order.confirmed_at is None
        await act(db, c, reviewer, "trade", order.id, "approve")
        res = await client.post(url)
        assert res.status_code == 200, res.text[:240]
        assert res.json()["status"] == "confirmed" and res.json()["id"] == order.id
        assert (await client.post(url)).status_code == 409
    await db.refresh(order)
    assert order.status == "confirmed" and order.confirmed_at is not None
    assert await _stock(db, item) == (None, 0, 0)
    assert (await db.scalars(journals)).all() == before
    changes = await history(db, c.id, actor_id=director.id, entity="trade_documents")
    assert any(e["entity_id"] == str(order.id) and "status" in e["changed"] for e in changes)

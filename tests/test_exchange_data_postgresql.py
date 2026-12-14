"""Disposable PostgreSQL, actual ERP HTTP endpoints and synthetic company data."""
import asyncio
from base64 import b64encode
from datetime import date, datetime, timezone
from unittest.mock import patch
from decimal import Decimal
from hashlib import sha256
from uuid import uuid4

import pytest
from sqlalchemy import func, select

from exchange_fixtures import (_profit_runtime, _management_runtime, _treasury_runtime, _fx_runtime,
                              _reports_runtime, _control_runtime, _exchange_runtime, exchange_db)
from test_exchange_data import encode, envelope, privat
from test_profit_tax_postgresql import api, rights
from test_profit_tax_ledger_postgresql import _account, _open_month, seed_profit_company
from test_reports_stock_postgresql import _item, _save

from app.models.bank_account import BankAccount
from app.models.bank_statement import BankStatement
from app.models.bank_statement_line import BankStatementLine
from app.models.counterparty import Counterparty
from app.models.journal_entry import JournalEntry
from app.models.payment import Payment
from app.models.trade_document import TradeDocument
from app.models.trade_document_line import TradeDocumentLine
from app.services.exchange_data import WRITE
from app.services.payment_lifecycle_service import cancel_payment, confirm_payment

pytestmark = pytest.mark.asyncio
DAY = date(2026, 4, 1)
BASE = "https://example.test/api/v1/companies/{}/exchange/files"


async def _seed(db, *, viewer=False):
    company, user = await seed_profit_company(db)
    permissions = {"reports.read", "journal_entries.read"}
    if not viewer:
        permissions.update(*WRITE.values())
    await rights(db, company, user, permissions)
    await _open_month(db, company.id, DAY)
    from app.models.account import Account
    for code in ("371", "681", "311"):
        credit = code == "681"
        gl = await _save(db, Account(company_id=company.id, code=code, name="Тест " + code, is_system=True,
                                     account_type="liability" if credit else "asset",
                                     normal_balance="credit" if credit else "debit"))
    bank = await _save(db, BankAccount(company_id=company.id, accounting_account_id=gl.id,
                                       name="Тест", account_number="TEST-001", currency_code="UAH"))
    partner = await _save(db, Counterparty(company_id=company.id, name="Тест", edrpou="00020021",
                                           counterparty_type="both"))
    await db.commit()
    return company, user, bank, partner


async def _file(client, company, kind, value=None, target=None, *, status=200, key=None):
    request = dict(kind=kind, flow="export" if value is None else "import", request_key=key or uuid4().hex)
    if value is not None:
        request["content"] = b64encode(encode(value)).decode()
    if target is not None:
        request["target_id"] = target
    response = await client.post(BASE.format(company.id), json=request)
    assert response.status_code == status, (kind, response.status_code, response.text[:200])
    return response.json()


async def _export(client, company, kind, target):
    record = await _file(client, company, kind, target=target)
    resp = await client.get(BASE.format(company.id) + f"/{record['id']}/download")
    assert resp.status_code == 200 and sha256(resp.content).hexdigest() == record["sha256"]
    assert record["target_id"] == target
    return resp.json()


async def _count(db, model, cid):
    return await db.scalar(select(func.count()).select_from(model).where(model.company_id == cid))


async def test_statement_final_batch_replay_overlap_account_and_export(exchange_db):
    db = exchange_db
    c, u, bank, _ = await _seed(db)
    _, _, foreign, _ = await _seed(db)
    key, packet = uuid4().hex, privat()
    async with api(db, c, u) as client:
        await _file(client, c, "bank_statement", packet, foreign.id, status=409)
        await _file(client, c, "bank_statement", privat("TEST-002"), bank.id, status=409)
        await _file(client, c, "bank_statement", dict(packet, exist_next_page=True), bank.id, status=409)
        assert not await _count(db, BankStatement, c.id)
        first = await _file(client, c, "bank_statement", packet, bank.id, key=key)
        replay = await _file(client, c, "bank_statement", packet, bank.id, key=key)
        assert first["id"] == replay["id"]
        lines = list(await db.scalars(select(BankStatementLine).where(BankStatementLine.company_id == c.id)
                                      .order_by(BankStatementLine.id)))
        assert [x.amount for x in lines] == [Decimal("12.01"), Decimal("-2.01")]
        assert all(x.transaction_date == x.value_date == DAY for x in lines)
        out = await _export(client, c, "bank_statement", first["target_id"])
        assert out["data"]["account_number"] == bank.account_number
        assert out["data"]["lines"][1]["amount"] == "-2.01"
        out["data"]["external_id"] = "different-batch"
        out["data"]["lines"][0]["external_line_id"] = "NEW"
        await _file(client, c, "bank_statement", out, bank.id, status=409)
        out["data"]["lines"][1]["external_line_id"] = "NEW2"
        await _file(client, c, "bank_statement", out, bank.id)
        assert await _count(db, BankStatement, c.id) == 2
        assert await _count(db, BankStatementLine, c.id) == 4
        assert not await _count(db, Payment, c.id)
        assert not await _count(db, JournalEntry, c.id)


async def test_counterparty_roundtrip_conflicts_permissions_and_foreign_id(exchange_db):
    db = exchange_db
    c, u, _, party = await _seed(db)
    other, limited, _, foreign = await _seed(db, viewer=True)
    async with api(db, c, u) as client:
        await _file(client, c, "counterparty", target=foreign.id, status=409)
        values = await _export(client, c, "counterparty", party.id)
        assert values["data"]["name"] == party.name and "company_id" not in values["data"]
        await _file(client, c, "counterparty", values, status=409)
        values["data"].update(name="Новий", edrpou="00020022")
        imported = await _file(client, c, "counterparty", values)
        assert (await db.get(Counterparty, imported["target_id"])).name == "Новий"
        assert await _count(db, Counterparty, c.id) == 2
    async with api(db, other, limited) as client:
        await _file(client, other, "counterparty", values, status=403)
        assert await _count(db, Counterparty, other.id) == 1


async def test_trade_draft_complete_lines_atomic_foreign_and_open_period(exchange_db):
    db = exchange_db
    c, u, _, party = await _seed(db)
    other, _, _, _ = await _seed(db)
    mine, foreign = await _item(db, c), await _item(db, other)
    await db.commit()
    row = dict(product_id=mine["product_id"], warehouse_id=mine["warehouse_id"],
               quantity="1.5000", unit_price="8.4200")
    data = dict(number="EX-21", direction="purchase", kind="order", document_date=DAY.isoformat(),
                counterparty_id=party.id, currency_code="UAH",
                lines=[row, dict(row, product_id=foreign["product_id"])])
    async with api(db, c, u) as client:
        await _file(client, c, "trade", envelope("trade", data, c.id), status=409)
        assert not await _count(db, TradeDocument, c.id)
        data["lines"][1] = dict(row, unit_price="10.0000", discount_percent="10.00")
        await _file(client, c, "trade", envelope("trade", dict(data, document_date="2025-01-01"), c.id),
                    status=409)
        item = await _file(client, c, "trade", envelope("trade", data, c.id))
        draft = await db.get(TradeDocument, item["target_id"])
        assert draft.status == "draft" and draft.created_by == u.id
        assert await _count(db, TradeDocumentLine, c.id) == 2
        exported = await _export(client, c, "trade", draft.id)
        assert [Decimal(r["unit_price"]) for r in exported["data"]["lines"]] == [Decimal("8.42"), Decimal("9")]
        exported["data"]["number"] = "EX-22"
        await _file(client, c, "trade", exported)
        assert await _count(db, TradeDocumentLine, c.id) == 4
        assert not await _count(db, JournalEntry, c.id)


async def test_outgoing_only_own_draft_export_after_separate_confirmation(exchange_db):
    db = exchange_db
    c, u, bank, partner = await _seed(db)
    _, _, foreign, _ = await _seed(db)
    data = dict(number="P-21", amount="100.01", currency_code="UAH", direction="outgoing",
                counterparty_id=partner.id, payment_date=DAY.isoformat(), bank_account_id=bank.id)
    async with api(db, c, u) as client:
        bad = envelope("payment", dict(data, bank_account_id=foreign.id), c.id)
        await _file(client, c, "payment", bad, status=409)
        entry = await _file(client, c, "payment", envelope("payment", data, c.id))
        pid = entry["target_id"]
        draft = await db.get(Payment, pid)
        assert draft.status == "draft" and draft.amount == Decimal("100.01")
        await _file(client, c, "payment", target=pid, status=409)
        assert not await _count(db, JournalEntry, c.id)
        with patch("app.services.payment_lifecycle_service.datetime") as clock:
            clock.now.return_value = datetime(2026, 4, 1, 10, tzinfo=timezone.utc)
            await confirm_payment(db, company_id=c.id, payment_id=pid, confirmed_by=u.id)
        await db.commit()
        receipt = await _export(client, c, "payment", pid)
        assert receipt["data"]["amount"] == "100.01" and receipt["purpose"] == "internal_copy_only"
        receipt["data"]["number"] = "P-22"
        reopened = await _file(client, c, "payment", receipt)
        assert (await db.get(Payment, reopened["target_id"])).status == "draft"
        assert await _count(db, JournalEntry, c.id) == 1

        with patch("app.services.payment_lifecycle_service.datetime") as clock:
            clock.now.return_value = datetime(2026, 4, 1, 11, tzinfo=timezone.utc)
            await cancel_payment(db, company_id=c.id, payment_id=pid, cancelled_by=u.id)
        await db.commit()
        await _file(client, c, "payment", target=pid, status=409)
        assert await _count(db, JournalEntry, c.id) == 2


async def test_two_different_statements_one_overlapping_transaction(exchange_db):
    db = exchange_db
    c, u, bank, _ = await _seed(db)
    left, right = privat(), privat()
    right["transactions"][1]["ID"] = "3"
    async with api(db, c, u) as client:
        async def submit(data):
            request = dict(kind="bank_statement", flow="import", request_key=uuid4().hex,
                           content=b64encode(encode(data)).decode(), target_id=bank.id)
            return await client.post(BASE.format(c.id), json=request)
        results = await asyncio.gather(submit(left), submit(right))
    assert sorted(x.status_code for x in results) == [200, 409]
    assert await _count(db, BankStatement, c.id) == 1
    assert await _count(db, BankStatementLine, c.id) == 2

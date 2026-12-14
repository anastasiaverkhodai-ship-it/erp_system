"""Exercise the desk payloads via the normal JWT routes on an isolated PostgreSQL cluster."""
from copy import deepcopy
from decimal import Decimal
import os

import pytest
import pytest_asyncio
from sqlalchemy import select, text
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import create_async_engine
from sqlalchemy.pool import NullPool

from app.models.document import Document
from app.models.journal_entry import JournalEntry
from app.models.payment import Payment
from app.models.stock_ledger import StockLedger
from desk_fixtures import (_profit_runtime, _management_runtime, _treasury_runtime, _fx_runtime,
                           _reports_runtime, _control_runtime, _exchange_runtime, _desk_runtime, desk_db)
from test_desk_trade import forms
from test_profit_tax_ledger_postgresql import _account, seed_profit_company
from test_profit_tax_postgresql import api, rights
from tests.hr.payroll_migrated_evidence_fixtures import require_private_socket


pytestmark = pytest.mark.asyncio
READ = {"accounts.read", "bank_accounts.read", "cash_desks.read", "payments.read", "counterparties.read",
        "contracts.read", "products.read", "documents.read", "warehouse.read", "reports.read",
        "trade_documents.read", "journal_entries.read"}
WRITE = {"bank_accounts.manage", "cash_desks.manage", "payments.manage", "contracts.create",
         "counterparties.create", "products.create", "documents.create", "warehouse.create"}


@pytest_asyncio.fixture(scope="module", autouse=True)
async def trade_runtime(_desk_runtime):
    # The treasury fixture only reads contracts. Restore missing insert grants after these tests.
    url = make_url(os.environ["ERP_TEST_OBSERVER_DATABASE_URL"])
    directory = require_private_socket(_desk_runtime, url)
    owner = create_async_engine(url, poolclass=NullPool)
    undo = []
    try:
        async with owner.begin() as conn:
            assert await conn.scalar(text("select current_database()")) == _desk_runtime.database
            assert await conn.scalar(text("show data_directory")) == str(directory / "pg")
            assert not await conn.scalar(text("show listen_addresses"))
            assert await conn.scalar(text("select version_num from alembic_version")) == "p21ex261214"
            if not await conn.scalar(text("select has_table_privilege('erp_user','contracts','INSERT')")):
                await conn.execute(text("GRANT INSERT ON public.contracts TO erp_user"))
                undo.append("REVOKE INSERT ON public.contracts FROM erp_user")
            seq = await conn.scalar(text("select pg_get_serial_sequence('contracts','id')"))
            if seq and not await conn.scalar(text("select has_sequence_privilege('erp_user',:s,'USAGE')"), {"s":seq}):
                assert seq == "public.contracts_id_seq"
                await conn.execute(text("GRANT USAGE ON SEQUENCE public.contracts_id_seq TO erp_user"))
                undo.append("REVOKE USAGE ON SEQUENCE public.contracts_id_seq FROM erp_user")
        try:
            yield
        finally:
            async with owner.begin() as conn:
                for command in reversed(undo):
                    await conn.execute(text(command))
    finally:
        await owner.dispose()


def base(company):
    return f"https://example.test/api/v1/companies/{company.id}/"


async def send(client, url, data, expected=201):
    response = await client.post(url, json=data)
    assert response.status_code == expected, (url, response.text[:300])
    return response.json()


async def read(client, url):
    response = await client.get(url)
    assert response.status_code == 200, (url, response.text[:300])
    return response.json()


async def test_payment_sources_contract_and_drafts(desk_db, forms):
    db = desk_db
    company, actor = await seed_profit_company(db)
    other, _ = await seed_profit_company(db)
    await rights(db, company, actor, READ | WRITE)
    bank_id = (await _account(db, company.id, "311")).id
    cash_id = (await _account(db, company.id, "301")).id
    foreign_id = (await _account(db, other.id, "311")).id
    await db.commit()
    data = deepcopy(forms["drafts"])
    url = base(company)
    async with api(db, company, actor) as client:
        party = await send(client, url+"counterparties", data["catalog/counterparties"])
        contract = dict(data["catalog/contracts"], counterparty_id=party["id"])
        saved = await send(client, url+"contracts", contract)
        assert saved["status"] == "draft"
        await send(client, url+"contracts", contract, 409)
        assert await read(client, url+"contracts") == [saved]
        refs = {}
        for module, tab, route, key, account, rejected in [
            ("bank", "accounts", "bank-accounts", "bank_account_id", bank_id, 422),
            ("cash", "desks", "cash-desks", "cash_desk_id", cash_id, 400),
        ]:
            card = dict(data[module+"/"+tab], accounting_account_id=account)
            await send(client, url+route, dict(card, accounting_account_id=foreign_id), rejected)
            source = await send(client, url+route, card)
            assert source["company_id"] == company.id and source["is_active"]
            assert await read(client, url+route) == [source]
            refs[key] = source["id"]
            body = dict(data[module+"/payments"], number="T-"+module, counterparty_id=party["id"])
            body[key] = source["id"]
            if module == "cash":
                body.update(amount="70.01", direction="outgoing")
            await send(client, url+"payments", dict(body, currency_code="USD"), 422)
            await send(client, url+"payments", dict(body, contract_id=saved["id"]), 422)
            payment = await send(client, url+"payments", body)
            assert payment["status"] == "draft" and payment[key] == source["id"]
            assert Decimal(payment["amount"]) == Decimal(body["amount"])
        await send(client, url+"payments", dict(body, number="T-mixed", **refs), 409)
        listing = await read(client, url+"payments")
        assert {p["number"] for p in listing} == {"T-bank", "T-cash"}
        assert "bank_statement" in (await read(client, url+"exchange/status"))["imports"]
        assert (await client.get(base(other)+"payments")).status_code == 403
    rows = (await db.scalars(select(Payment).where(Payment.company_id == company.id))).all()
    assert {(p.number, p.amount, p.cash_desk_id, p.bank_account_id) for p in rows} == {
        ("T-bank", Decimal("9007199254740993.05"), None, refs["bank_account_id"]),
        ("T-cash", Decimal("70.01"), refs["cash_desk_id"], None),
    }
    assert all(p.status == "draft" and not p.confirmed_at for p in rows)
    assert not await db.scalar(select(JournalEntry.id).where(JournalEntry.company_id == company.id))


async def test_stock_draft_rollback_and_reports(desk_db, forms):
    db = desk_db
    company, actor = await seed_profit_company(db)
    other, peer = await seed_profit_company(db)
    await rights(db, company, actor, READ | WRITE)
    await rights(db, other, peer, READ | WRITE)
    await db.commit()
    data = deepcopy(forms["drafts"])
    async with api(db, other, peer) as client:
        foreign = await send(client, base(other)+"warehouses", data["stock/warehouses"])
    url = base(company)
    async with api(db, company, actor) as client:
        product = await send(client, url+"products", data["catalog/products"])
        depot = await send(client, url+"warehouses", data["stock/warehouses"])
        draft = data["stock/documents"]
        for line in draft["lines"]:
            line.update(product_id=product["id"], warehouse_id=depot["id"])
        invalid = deepcopy(draft)
        invalid["lines"][1]["warehouse_id"] = foreign["id"]
        await send(client, url+"documents", invalid, 400)
        assert not await read(client, url+"documents")
        result = await send(client, url+"documents", draft)
        assert result["status"] == "draft" and len(result["lines"]) == 2
        assert {Decimal(line["price"]) for line in result["lines"]} == {Decimal("12.3456")}
        await send(client, url+"documents", draft, 409)
        assert await read(client, url+"documents") == [result]
        for spec in forms["reports"].values():
            report = dict(spec, warehouse_id=depot["id"], product_id=product["id"])
            rows = await send(client, url+"reports/query", report, 200)
            assert rows["kind"] == spec["kind"] and not rows["rows"]
            await send(client, url+"reports/query", dict(report, warehouse_id=foreign["id"]), 409)
    assert list(await db.scalars(select(Document.id).where(Document.company_id == company.id))) == [result["id"]]
    for model in (StockLedger, JournalEntry):
        assert not await db.scalar(select(model.id).where(model.company_id == company.id))


async def test_reader_cannot_create_drafts(desk_db, forms):
    company, actor = await seed_profit_company(desk_db)
    await rights(desk_db, company, actor, READ)
    await desk_db.commit()
    async with api(desk_db, company, actor) as client:
        for route, view in [
            ("bank-accounts","bank/accounts"), ("cash-desks","cash/desks"), ("contracts","catalog/contracts"),
            ("documents","stock/documents"), ("payments","cash/payments"), ("payments","bank/payments"),
        ]:
            await send(client, base(company)+route, forms["drafts"][view], 403)
            assert not await read(client, base(company)+route)

"""Requests go through real authentication and company-scoped accounting in a private cluster."""
import csv
from datetime import date, timedelta
from io import BytesIO, StringIO
from pathlib import Path
from unittest.mock import patch
from zipfile import ZipFile

import pytest
from sqlalchemy import select, text

from reports_fixtures import _profit_runtime, _management_runtime, _treasury_runtime, _fx_runtime, _reports_runtime, reports_db
from fx_fixtures import fx_feed
from test_fx_postgresql import FULL as FX_PERMISSIONS, END, NEXT, book, client_for, operation, seed_fx
from test_fx_payable_postgresql import _expense
from test_reports_debt_postgresql import _bill
from test_reports_stock_postgresql import _fifo, START as STOCK_START, END as STOCK_END
from test_profit_tax_postgresql import api, rights
from test_profit_tax_ledger_postgresql import _account, post_pair, seed_profit_company
from test_management_sales_postgresql import DAY, LATER, _sale, _return
from app.api.v1.reports import REPORTS
from app.core.security import hash_password
from app.models.account import Account
from app.models.company import Company
from app.models.user import User
from app.services.accounting_reversal import reverse_journal_entry
from app.services.reports_export import MIME
from app.services.treasury import today


pytestmark = pytest.mark.asyncio
BASE = {"reports.read", "journal_entries.read"}
FULL = BASE.union(*(r[2] for r in REPORTS.values()))
PATH = "https://example.test/api/v1/companies/{}/reports/"


async def seed_reports(db, *, browser=False):
    if browser:
        company = Company(name="ТОВ «Вектор» · тестове підприємство")
        actor = User(email="reports.author@example.com", password_hash=hash_password("test-only-reports"),
                     first_name="Тест", last_name="Бухгалтер", is_active=True)
        db.add_all((company, actor))
        await db.flush()
    else:
        company, actor = await seed_profit_company(db)
    await rights(db, company, actor, FULL)
    day = today()
    start = day.replace(day=1)
    await post_pair(db, company.id, actor.id, start-timedelta(days=1), "311", "361", "185000.00")
    for n, value in enumerate((73000, -46500, 104000, -32500, 56000, -68500, 87000)):
        date = start + timedelta(days=n * (day.day-1)//6)
        pair = ("311", "361") if value > 0 else ("631", "311")
        await post_pair(db, company.id, actor.id, date, *pair, str(abs(value)))
    for code in ("641", "643", "644", "702"):
        await _account(db, company.id, code)
    await db.commit()
    return company, actor


def query(kind, start=DAY, end=DAY, **filters):
    return dict(kind=kind, start=start.isoformat(), end=end.isoformat(), **filters)


async def read(client, c, data):
    resp = await client.post(PATH.format(c.id)+"query", json=data)
    assert resp.status_code == 200, resp.text[:400]
    assert resp.headers["cache-control"] == "no-store"
    result = resp.json()
    assert result["company_id"] == c.id and result["kind"] == data["kind"]
    return result


async def test_read_privileges_for_configured_application_role(reports_db):
    sql = Path(__file__).resolve().parents[1] / "scripts/check_reports_access.sql"
    assert (await reports_db.execute(text(sql.read_text()))).all() == []


async def test_catalog_all_reports_pinned_to_readonly_snapshot_and_real_exports(reports_db):
    db = reports_db
    c, u = await seed_reports(db)
    url = PATH.format(c.id)
    async with api(db, c, u) as client:
        response = await client.get(url+"catalog")
        assert response.status_code == 200
        catalog = response.json()
        assert [x["kind"] for x in catalog["reports"]] == list(REPORTS)
        for kind in REPORTS:
            spec = query(kind, today().replace(day=1), today())
            original = REPORTS[kind]

            async def verify(session, cid, data):
                assert await session.scalar(text("show transaction_read_only")) == "on"
                assert await session.scalar(text("show transaction_isolation")) == "repeatable read"
                return await original[3](session, cid, data)

            with patch.dict(REPORTS, {kind: (*original[:3], verify)}):
                result = await read(client, c, spec)
            assert result == await read(client, c, spec)
            if kind == "cash":
                assert [v["value"] for v in result["metrics"]] == ["185000.00", "320000.00", "147500.00", "357500.00"]
                assert len(result["rows"]) == 7
            for fmt, content_type in MIME.items():
                res = await client.post(url+"export/"+fmt, json=dict(spec, hash=result["hash"]))
                assert res.status_code == 200, (kind, fmt, res.text[:240])
                assert res.headers["content-type"].startswith(content_type)
                assert res.headers["cache-control"] == "no-store"
                assert res.headers["content-disposition"].endswith('.'+fmt+'"')
                if fmt == "csv":
                    lines = list(csv.reader(StringIO(res.content.decode("utf-8-sig")), delimiter=";"))
                    assert lines[0] == [x["label"] for x in result["columns"]]
                    assert len(lines) == 1 + len(result["rows"])
                if fmt == "pdf":
                    assert res.content.startswith(b"%PDF-") and b"/FontFile2" in res.content
                if fmt == "xlsx":
                    with ZipFile(BytesIO(res.content)) as xlsx:
                        assert xlsx.testzip() is None
                        assert result["hash"].encode() in xlsx.read("xl/sharedStrings.xml")


async def test_missing_rights_filters_duplicates_and_changed_export(reports_db):
    db = reports_db
    c, u = await seed_reports(db)
    other, owner = await seed_profit_company(db)
    foreign = await _account(db, other.id, "311")
    await rights(db, other, owner, BASE)
    await db.commit()
    uri = PATH.format(c.id)
    spec = query("cash", today().replace(day=1), today())
    async with api(db, c, None) as guest:
        assert (await guest.get(uri+"catalog")).status_code == 401
    async with api(db, other, owner) as limited:
        catalog = (await limited.get(PATH.format(other.id)+"catalog")).json()
        assert not any(catalog[k] for k in ("products", "accounts", "warehouses", "counterparties"))
        assert [r["kind"] for r in catalog["reports"]] == ["management"]
        assert (await limited.post(PATH.format(other.id)+"query", json=spec)).status_code == 403
        assert (await limited.post(uri+"query", json=spec)).status_code == 403
    async with api(db, c, u) as client:
        result = await read(client, c, spec)
        assert (await client.post(uri+"query", json=dict(spec, account_id=foreign.id))).status_code == 409
        invalid = await db.scalar(select(Account.id).where(Account.company_id == c.id, Account.code == "631"))
        assert (await client.post(uri+"query", json=dict(spec, account_id=invalid))).status_code == 409
        for fields in ({"account_id": True}, {"extra": "raw"}, {"product_id": 1}, {"end": "1999-01-01"},
                       {"start": "1900-01-01"}, {"kind": "payroll"}, {"account_id": None}):
            assert (await client.post(uri+"query", json={**spec, **fields})).status_code == 422
        assert (await client.post(uri+"query", content=b'{"kind":"vat","kind":"cash"}',
                                  headers={"Content-Type": "application/json"})).status_code == 422
        assert (await client.post(uri+"export/xml", json=dict(spec, hash=result["hash"]))).status_code == 422
        await post_pair(db, c.id, u.id, today(), "311", "361", "0.01")
        await db.commit()
        for fmt in MIME:
            stale = await client.post(uri+"export/"+fmt, json=dict(spec, hash=result["hash"]))
            assert stale.status_code == 409 and "attachment" not in stale.headers
        assert (await read(client, c, spec))["metrics"][-1]["value"] == "357500.01"


async def test_posted_cash_transfer_reversal_fx_and_trial(reports_db):
    db = reports_db
    c, u = await seed_profit_company(db)
    await rights(db, c, u, FULL)
    await post_pair(db, c.id, u.id, DAY-timedelta(days=1), "311", "361", "500.01")
    transfer = await post_pair(db, c.id, u.id, DAY, "301", "311", "115.00")
    await post_pair(db, c.id, u.id, DAY, "312", "714", "5.24")
    await post_pair(db, c.id, u.id, DAY, "631", "301", "23.15")
    await post_pair(db, c.id, u.id, DAY, "311", "361", "999.99", draft=True)
    await post_pair(db, c.id, u.id, LATER, "311", "361", "40.00")
    await reverse_journal_entry(db, c.id, transfer.id, LATER, u.id)
    account = await _account(db, c.id, "301")
    await db.commit()
    async with api(db, c, u) as client:
        cash = await read(client, c, query("cash"))
        assert [m["value"] for m in cash["metrics"]] == ["500.01", "0.00", "23.15", "482.10"]
        assert [x["values"]["transfer"] for x in cash["rows"]] == ["0.00", "5.24", "0.00"]
        filtered = await read(client, c, query("cash", account_id=account.id))
        assert filtered["metrics"][-1]["value"] == "91.85"
        later = await read(client, c, query("cash", LATER, LATER, account_id=account.id))
        assert later["metrics"][-1]["value"] == "-23.15"
        ledger = await read(client, c, query("ledger", DAY, LATER, account_id=account.id))
        assert len(ledger["rows"]) == 3 and ledger["rows"][-1]["values"]["reversal"] == str(transfer.id)
        trial = await read(client, c, query("trial", DAY, LATER, account_id=account.id))
        assert trial["rows"][0]["values"]["closing_credit"] == "23.15"


async def test_sales_with_tax_draft_cost_and_vat_controls(reports_db):
    db = reports_db
    c, u = await seed_profit_company(db)
    await rights(db, c, u, FULL)
    product, buyer, invoice, *_ = await _sale(db, c, u, vat=True)
    await post_pair(db, c.id, u.id, DAY, "92", "631", "21.03")
    await post_pair(db, c.id, u.id, DAY, "361", "702", "777", draft=True)
    for code in ("641", "643", "644", "702"):
        await _account(db, c.id, code)
    await db.commit()
    async with api(db, c, u) as client:
        result = await read(client, c, query("sales", product_id=product.id, counterparty_id=buyer.id))
        assert len(result["rows"]) == 1
        values = result["rows"][0]["values"]
        assert [values[k] for k in ("revenue", "cost", "profit", "margin")] == ["100.00", "60.00", "40.00", "40.00"]
        assert result["rows"][0]["details"]["Рахунки на оплату"] == str(invoice.id)
        assert (await read(client, c, query("management")))["metrics"][-1]["value"] == "18.97"
        vat = await read(client, c, query("vat"))
        assert vat["rows"] and vat["metrics"][0]["value"] == "20.00"
        assert any("missing_tax_document" in w for w in vat["warnings"])


async def test_no_cost_assignment_cannot_fabricate_margin_and_missing_vat_profile(reports_db):
    db = reports_db
    c, u = await seed_profit_company(db)
    await rights(db, c, u, FULL)
    await post_pair(db, c.id, u.id, DAY, "361", "702", "40.00")
    await db.commit()
    async with api(db, c, u) as client:
        sales = await read(client, c, query("sales"))
        assert sales["rows"][0]["values"]["profit"] is None
        assert sales["metrics"][-1]["value"] is None and sales["warnings"]
        assert (await client.post(PATH.format(c.id)+"query", json=query("vat"))).status_code == 409


async def test_sales_returns_are_dated_and_recompute_margin(reports_db):
    db = reports_db
    c, u = await seed_profit_company(db)
    await rights(db, c, u, FULL)
    *_, sale, shipment, basis = await _sale(db, c, u)
    await _return(db, c, u, sale, shipment, basis)
    await db.commit()
    async with api(db, c, u) as client:
        for period, expected in (
                ((DAY, DAY), ["100.00", "60.00", "40.00", "40.00"]),
                ((LATER, LATER), ["-50.00", "-30.00", "-20.00", None]),
                ((DAY, LATER), ["50.00", "30.00", "20.00", "40.00"])):
            result = await read(client, c, query("sales", *period))
            assert [v["value"] for v in result["metrics"]] == expected


async def test_foreign_payment_currency_difference_and_reversal_are_separate(reports_db, fx_feed):
    db = reports_db
    c, u, usd, local, party, _ = await seed_fx(db, permissions=FULL.union(FX_PERMISSIONS))
    expense = await _expense(db, c.id)
    async with client_for(db, c, u) as client:
        await book(client, operation("buy", bank_id=usd.id, uah_bank_id=local.id, amount="100.00", actual_uah="4212.50"))
        debt, _ = await book(client, operation("payable", amount="100.00",
                                              counterparty_id=party.id, account_id=expense))
        paid, _ = await book(client, operation("settle", END, amount="40.00", bank_id=usd.id, debt_id=debt["id"]))
        await book(client, operation("reverse", NEXT, event_id=paid["id"]))
        for day, incoming, outgoing, effect, closing in (
                (END, "0.00", "1720.00", "40.00", "298307.50"),
                (NEXT, "1720.00", "0.00", "-40.00", "299987.50")):
            when = date.fromisoformat(day)
            result = await read(client, c, query("cash", when, when))
            assert len(result["rows"]) == 1
            r = result["rows"][0]["values"]
            assert (r["incoming"], r["outgoing"], r["transfer"], r["closing"]) == (incoming, outgoing, effect, closing)


@pytest.mark.parametrize("kind", ["statement", "aging", "stock", "movements"])
async def test_filtered_posted_sources_and_all_formats(reports_db, kind):
    db = reports_db
    c, u = await seed_profit_company(db)
    await rights(db, c, u, FULL)
    if kind in {"stock", "movements"}:
        item = await _fifo(db, c, u)
        spec = query(kind, STOCK_START, STOCK_END, product_id=item["product_id"], warehouse_id=item["warehouse_id"])
    else:
        item = await _bill(db, c, u)
        spec = query(kind, DAY, LATER, counterparty_id=item.counterparty_id, side="customer")
    await db.commit()
    async with api(db, c, u) as client:
        result = await read(client, c, spec)
        assert result["rows"] and result["rows"][0]["details"] and len(result["filters"]) == 2
        for fmt in MIME:
            res = await client.post(PATH.format(c.id)+"export/"+fmt, json=dict(spec, hash=result["hash"]))
            assert res.status_code == 200 and res.content

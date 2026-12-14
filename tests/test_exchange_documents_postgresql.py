"""Block 21.2. Real ERP documents, isolated PostgreSQL and HTTP. No external submissions."""
from base64 import b64encode
from datetime import date
from decimal import Decimal
from hashlib import sha256
from io import BytesIO
import json
from uuid import uuid4
from zipfile import ZIP_DEFLATED, ZipFile

import pytest
from sqlalchemy import func, select

from exchange_fixtures import (_profit_runtime, _management_runtime, _treasury_runtime, _fx_runtime,
                              _reports_runtime, _control_runtime, _exchange_runtime, exchange_db)
from test_exchange_postgresql import FULL, seed_exchange, url
from test_profit_tax_postgresql import api, rights
from test_profit_tax_ledger_postgresql import _open_month
from test_profit_tax_xml_postgresql import _asset, _company, _config, _draft, _requisites
from test_reports_stock_postgresql import _item, _save

from app.models.counterparty import Counterparty
from app.models.exchange import ExchangeEvent, ExchangeFile
from app.models.journal_entry import JournalEntry
from app.models.trade_document import TradeDocument
from app.models.trade_document_line import TradeDocumentLine


pytestmark = pytest.mark.asyncio


async def _write(client, company, *, kind, raw=None, source=None, key=None, expected=200):
    body = dict(kind=kind, flow="export" if raw is None else "import", request_key=key or uuid4().hex)
    if raw is None:
        body["target_id"] = source
    else:
        body["content"] = b64encode(raw).decode("ascii")
    response = await client.post(url(company, "files"), json=body)
    assert response.status_code == expected, (response.status_code, response.text[:150])
    assert "1111111111" not in response.text and "Тестова адреса" not in response.text
    if expected != 200:
        return
    row = response.json()
    assert row["kind"] == kind and row["flow"] == body["flow"] and row["verified"] is False
    if raw is not None:
        assert row["sha256"] == sha256(raw).hexdigest() and row["size"] == len(raw)
    return row


async def _read(client, company, row):
    response = await client.get(url(company, f"files/{row['id']}/download"))
    assert response.status_code == 200 and response.headers["cache-control"] == "no-store"
    assert response.headers["X-ERP-Filing-Status"] == "BLOCKED"
    assert sha256(response.content).hexdigest() == response.headers["X-ERP-SHA256"] == row["sha256"]
    return response.content


async def _count(db, company, model=ExchangeFile):
    return await db.scalar(select(func.count()).select_from(model).where(model.company_id == company.id))


async def test_confirmed_edi_without_internal_ids_reaches_only_the_named_recipient(exchange_db):
    db = exchange_db
    sender, user = await seed_exchange(db, grants=FULL | {"trade_documents.confirm"})
    receiver, reader = await seed_exchange(db)
    other, outsider = await seed_exchange(db)
    party = await _save(db, Counterparty(company_id=sender.id, name=receiver.name,
                                        counterparty_type="supplier", edrpou=receiver.edrpou))
    day = date(2026, 4, 1)
    await _open_month(db, sender.id, day)
    goods = await _item(db, sender)
    order = await _save(db, TradeDocument(company_id=sender.id, created_by=user.id, number="EDI-21",
        counterparty_id=party.id, direction="purchase", kind="order", status="draft",
        currency_code="UAH", document_date=day, payment_term_days=14))
    for pos, amount in enumerate(("15.1234", "11.00"), 1):
        await _save(db, TradeDocumentLine(**goods, trade_document_id=order.id, line_number=pos,
                                          quantity=Decimal(pos), unit_price=Decimal(amount)))
    await db.commit()
    async with api(db, sender, user) as client:
        await _write(client, sender, kind="edi", source=order.id, expected=409)
        confirm = f"https://example.test/api/v1/companies/{sender.id}/trade-documents/{order.id}/confirm"
        result = await client.post(confirm)
        assert result.status_code == 200 and result.json()["status"] == "confirmed", result.text[:150]
        row = await _write(client, sender, kind="edi", source=order.id)
        assert row["target_id"] == order.id
        original = await _read(client, sender, row)
        data = json.loads(original)
        assert data["format"] == "erp.edi.v1" and data["day"] == day.isoformat()
        assert (data["sender"], data["recipient"]) == (sender.edrpou, receiver.edrpou)
        assert (data["number"], data["type"], data["direction"]) == ("EDI-21", "order", "purchase")
        assert [Decimal(r["unit_price"]) for r in data["lines"]] == [Decimal("15.1234"), Decimal("11")]
        assert [Decimal(r["quantity"]) for r in data["lines"]] == [1, 2]
        assert all(r["sku"] == "SKU" and r["name"] == "Дошка" for r in data["lines"])
        assert all(k not in original for k in (b"company_id", b"product_id", b"created_by", b"warehouse_id"))
        await _write(client, sender, kind="edi", raw=original, expected=409)
    async with api(db, other, outsider) as client:
        await _write(client, other, kind="edi", raw=original, expected=409)
        await _write(client, other, kind="edi", source=order.id, expected=409)
        assert (await client.get(url(other, f"files/{row['id']}/download"))).status_code == 403
    async with api(db, receiver, reader) as client:
        for bad in (dict(data, recipient=other.edrpou), dict(data, sender=receiver.edrpou),
                    dict(data, day="2026-04-31"), dict(data, currency="USD"), dict(data, lines=[]),
                    dict(data, lines=[dict(data["lines"][0], quantity="0")]),
                    dict(data, lines=[dict(data["lines"][1], product_id=1)])):
            await _write(client, receiver, kind="edi", raw=json.dumps(bad).encode(), expected=409)
        assert await _count(db, receiver) == 0
        key = uuid4().hex
        stored = await _write(client, receiver, kind="edi", raw=original, key=key)
        replay = await _write(client, receiver, kind="edi", raw=original, key=key)
        assert replay == stored and stored["id"] != row["id"]
        assert await _read(client, receiver, stored) == original
        await _write(client, receiver, kind="edi", raw=original, expected=409)
    assert await _count(db, sender) == await _count(db, receiver) == 1
    assert await _count(db, other) == await _count(db, receiver, TradeDocument) == 0
    assert await _count(db, receiver, JournalEntry) == await _count(db, receiver, ExchangeEvent) == 0


async def _tax_company(db, *, assets=False):
    company, actor = await _company(db, months=9 if assets else 3)
    await rights(db, company, actor, {"reports.read"}, linked=False)
    await db.commit()
    return company, actor


async def _xml(client, company, draft, *, day, edition, forms):
    body = await _requisites(client, company, draft, filled_on=day)
    response = await client.post(f"https://example.test/api/v1/companies/{company.id}/profit-tax/"
                                 f"drafts/{draft['id']}/xml", json=body)
    assert response.status_code == 200
    assert response.headers["X-ERP-Filing-Status"] == "BLOCKED"
    assert response.headers["X-ERP-XML-Validation"] == "PASS"
    assert response.headers["X-ERP-Schema-Version"] == edition
    assert response.headers["X-ERP-Package-SHA256"] == sha256(response.content).hexdigest()
    with ZipFile(BytesIO(response.content)) as archive:
        assert archive.testzip() is None
        assert {file[14:22] for file in archive.namelist()} == forms
    return response.content


def _change(raw, *, remove=None, find=None, replace=None):
    target = BytesIO()
    changed = False
    with ZipFile(BytesIO(raw)) as archive, ZipFile(target, "w", compression=ZIP_DEFLATED) as rebuilt:
        for name in archive.namelist():
            if name[14:22] == remove:
                changed = True
                continue
            xml = archive.read(name)
            if find and not changed and find in xml:
                xml = xml.replace(find, replace, 1)
                changed = True
            rebuilt.writestr(name, xml)
    assert changed
    return target.getvalue()


async def test_14_single_xml_identity_xsd_rollback_and_lossless_storage(exchange_db):
    db = exchange_db
    company, actor = await _tax_company(db)
    other, outsider = await seed_exchange(db)
    restricted, limited = await seed_exchange(db, grants={"reports.read", "journal_entries.read"})
    journals = await _count(db, company, JournalEntry)
    async with api(db, company, actor) as client:
        draft = await _draft(client, await _config(client))
        raw = await _xml(client, company, draft, day="2026-04-15", edition="29", forms={"J0100129"})
        for bad in (b"wrong archive", raw[:29], raw[:-16],
                    _change(raw, find=b"<PERIOD_YEAR>2026", replace=b"<PERIOD_YEAR>2025"),
                    _change(raw, find=b"<HZY>2026", replace=b"<HZY>2025"),
                    _change(raw, find=b"<HZ>1</HZ>", replace=b"<HZN>1</HZN>"),
                    _change(raw, find=b"<H1KV>1</H1KV>", replace=b"<HHY>1</HHY>"),
                    _change(raw, find=b"<R019G3>18000", replace=b"<R019G3>invalid"),
                    _change(raw, find=b"<HTIN>" + company.edrpou.encode(), replace=b"<HTIN>" + other.edrpou.encode())):
            await _write(client, company, kind="tax", raw=bad, expected=409)
        assert await _count(db, company) == 0
        key = uuid4().hex
        imported = await _write(client, company, kind="tax", raw=raw, key=key)
        assert await _write(client, company, kind="tax", raw=raw, key=key) == imported
        assert await _read(client, company, imported) == raw
        await _write(client, company, kind="tax", raw=raw, expected=409)
        path = f"https://example.test/api/v1/companies/{company.id}/profit-tax/drafts/{draft['id']}"
        assert (await client.get(path)).json() == draft
    async with api(db, other, outsider) as client:
        await _write(client, other, kind="tax", raw=raw, expected=409)
    async with api(db, restricted, limited) as client:
        await _write(client, restricted, kind="tax", raw=raw, expected=403)
    assert await _count(db, other) == await _count(db, restricted) == 0
    assert await _count(db, company) == 1 and await _count(db, company, ExchangeEvent) == 0
    assert await _count(db, company, JournalEntry) == journals


async def test_14_linked_xml_am_ri_both_editions_and_broken_relationship(exchange_db):
    db = exchange_db
    company, actor = await _tax_company(db, assets=True)
    asset = await _asset(db, company, actor)
    before = await _count(db, company, JournalEntry)
    async with api(db, company, actor) as client:
        cfg = await _config(client)
        first = await _draft(client, cfg, assets=[asset])
        half = await _draft(client, cfg, "2026-06-30", prior=first, assets=[asset])
        nine = await _draft(client, cfg, "2026-09-30", prior=half, assets=[asset])
        for draft, day, edition in ((half, "2026-08-10", "29"), (nine, "2026-10-12", "30")):
            main, am, ri = ("J01001"+edition, "J01106"+edition, "J01118"+edition)
            raw = await _xml(client, company, draft, day=day, edition=edition, forms={main, am, ri})
            for bad in (_change(raw, remove=am), _change(raw, remove=main),
                        _change(raw, find=b'<DOC NUM="2" TYPE="1">', replace=b'<DOC NUM="1" TYPE="1">'),
                        _change(raw, find=b'<DOC NUM="1" TYPE="1">', replace=b'<DOC NUM="1" TYPE="2">'),
                        _change(raw, find=b'<DOC NUM="1" TYPE="2">', replace=b'<DOC NUM="1" TYPE="1">'),
                        _change(raw, find=b"<FILENAME>2650", replace=b"<FILENAME>2651")):
                await _write(client, company, kind="tax", raw=bad, expected=409)
            saved = await _write(client, company, kind="tax", raw=raw)
            assert await _read(client, company, saved) == raw
    assert await _count(db, company) == 2 and await _count(db, company, ExchangeEvent) == 0
    assert await _count(db, company, JournalEntry) == before

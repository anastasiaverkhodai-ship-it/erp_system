"""VAT export races with the same immutable snapshot, on independent app-role connections."""
import asyncio
from datetime import date, datetime, timezone
from decimal import Decimal
from hashlib import sha256

import pytest
from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.company_vat_policy import CompanyVatPolicy
from app.models.vat_declaration import VatDeclaration
from app.models.vat_declaration_export_artifact import VatDeclarationExportArtifact as Artifact
from app.services.vat_declaration_export_persistence_service import create_or_get_vat_declaration_export
from phase23_vat_fixtures import export_runtime
from profit_tax_fixtures import _profit_runtime, profit_db
from test_profit_tax_ledger_postgresql import seed_profit_company
from test_profit_tax_postgresql import api, rights


pytestmark = pytest.mark.asyncio


async def declaration(db):
    company, actor = await seed_profit_company(db)
    cid = company.id
    company.edrpou, company.vat_number = f"{73000000+cid:08}", f"{730000000000+cid:012}"
    await rights(db, company, actor, {"journal_entries.read", "journal_entries.approve"})
    policy = CompanyVatPolicy(company_id=cid, effective_from=date(2026, 1, 1),
        payer_status="vat_payer", vat_number=f"{740000000000+cid:012}",
        legal_basis="Синтетичний платник", allow_cash_method=False, created_by=actor.id)
    snapshot = VatDeclaration(company_id=cid, reporting_year=2026, reporting_month=9,
        period_start=date(2026, 9, 1), period_end=date(2026, 9, 30),
        source_cutoff_at=datetime(2026, 10, 1, tzinfo=timezone.utc), snapshot_version=1,
        output_taxable_base=Decimal("1000.00"), output_vat=Decimal("200.00"),
        input_taxable_base=Decimal("500.00"), input_vat_credit=Decimal("100.00"),
        opening_negative_carry=Decimal(0), vat_payable=Decimal("100.00"),
        current_period_negative=Decimal(0), closing_negative_carry=Decimal(0),
        currency_code="UAH", created_by=actor.id)
    db.add_all([snapshot, policy])
    await db.commit()
    return company, actor, snapshot, policy


@pytest.mark.parametrize("release", ["commit", "rollback"])
async def test_same_export_while_another_writer_is_uncommitted(profit_db, release):
    db = profit_db
    company, actor, snapshot, policy = await declaration(db)
    _, second = await seed_profit_company(db)
    await rights(db, company, second, {"journal_entries.approve"})
    await db.commit()
    second_id = second.id
    args = dict(company_id=company.id, created_by=actor.id, vat_declaration_id=snapshot.id)
    first = await create_or_get_vat_declaration_export(db, **args)
    first_id, xml = first.id, first.payload
    owner = await db.scalar(text("select pg_backend_pid()"))

    async def retry():
        async with AsyncSession(db.bind, expire_on_commit=False) as other:
            await other.execute(text("SET LOCAL lock_timeout='12s'"))
            item = await create_or_get_vat_declaration_export(other, **dict(args, created_by=second_id))
            await other.commit()
            return item.id, item.payload

    pending = asyncio.create_task(retry())
    try:
        async with db.bind.connect() as observer:
            async with asyncio.timeout(8):
                while not await observer.scalar(text(
                    "SELECT EXISTS(SELECT FROM pg_stat_activity WHERE datname=current_database() "
                    "AND :pid = ANY(pg_blocking_pids(pid)))"), {"pid": owner}):
                    if pending.done():
                        await pending
                        pytest.fail("Second export completed before first writer released its transaction")
                    await asyncio.sleep(0.02)
        await getattr(db, release)()
        identifier, stored = await pending
        assert (first_id == identifier) == (release == "commit")
        assert stored == xml
        winners = await db.execute(select(Artifact.id, Artifact.created_by).where(
            Artifact.vat_declaration_id == args["vat_declaration_id"]))
        expected_author = args["created_by"] if release == "commit" else second_id
        assert winners.all() == [(identifier, expected_author)]
    finally:
        if not pending.done():
            pending.cancel()
            await asyncio.gather(pending, return_exceptions=True)


async def test_export_scope_hash_identity_and_role(profit_db):
    db = profit_db
    c, u, s, p = await declaration(db)
    foreign, reader = await seed_profit_company(db)
    await rights(db, c, reader, {"journal_entries.read"})
    await rights(db, foreign, u, {"journal_entries.read", "journal_entries.approve"})
    await db.commit()
    url = f"https://example.test/api/v1/companies/{c.id}/vat-declarations/{s.id}/exports"
    outside = url.replace(f"/companies/{c.id}/", f"/companies/{foreign.id}/")
    async with api(db, c, u) as client:
        response = await client.post(url)
        assert response.status_code == 201, response.text[:190]
        record = response.json()
        assert record["official_xsd_verified"] is False
        assert (await client.post(url)).json()["id"] == record["id"]
        assert (await client.post(outside)).status_code == 409
        suffix = f"/{record['id']}/content"
        assert (await client.get(outside+suffix)).status_code == 404
        content = await client.get(url+suffix)
        assert content.status_code == 200
        assert content.headers["x-content-sha256"] == sha256(content.content).hexdigest() == record["payload_sha256"]
        assert p.vat_number.encode() in content.content and c.vat_number.encode() not in content.content
        c.name = "Зміна після формування"
        await db.commit()
        assert (await client.post(url)).status_code == 409
        assert (await client.get(url+suffix)).content == content.content
    async with api(db, c, reader) as client:
        assert (await client.post(url)).status_code == 403
        assert (await client.get(url+suffix)).content == content.content
    assert await db.scalar(select(func.count()).select_from(Artifact).where(Artifact.company_id == c.id)) == 1

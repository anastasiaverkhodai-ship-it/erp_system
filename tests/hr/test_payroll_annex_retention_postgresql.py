"""Retain internal annex candidates in a disposable, isolated PostgreSQL schema.

The declarations and receipt bytes are synthetic. Database validation enforces
the envelope and source scope; only an independent replay tests source drift.
"""
import asyncio
from base64 import b64decode, b64encode
from copy import deepcopy
from hashlib import sha256
import json
import os
from uuid import uuid4

import pytest
import pytest_asyncio
from sqlalchemy import select, text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.models.company import Company
from app.models.user import User
from app.services.payroll_annex_retention import load, reconcile, retain
from app.services.payroll_regulatory_draft_archive import create_draft_archive
from app.services.payroll_regulatory_report_service import create_payroll_regulatory_report
from test_payroll_regulatory_artifact_postgresql import employee_engine, tax_engine, psp_engine, artifact_engine
from test_payroll_regulatory_conditional_draft_postgresql import draft_case, still_draft
from test_payroll_regulatory_draft_replacement_postgresql import comparison, inputs
from test_payroll_tax_policy_corrections_postgresql import _install_guard_migration


pytestmark = [pytest.mark.asyncio, pytest.mark.skipif(
    os.environ.get("RUN_POSTGRES_E2E") != "1", reason="Disposable PostgreSQL required")]


@pytest_asyncio.fixture
async def annex_engine(artifact_engine):
    async with artifact_engine.connect() as conn:
        assert (await conn.scalar(text("SELECT current_schema()"))).startswith("test_employee_")
    await _install_guard_migration(artifact_engine, "p13annex261213_annex_archives.py")
    yield artifact_engine


async def prepare(db, kind, mode="original"):
    report, args = await draft_case(db, kind, inputs(kind))
    sources = args if mode == "original" else comparison(kind, mode, args)
    expected = await create_draft_archive(db, **sources)
    command = dict(actor_id=report.created_by, request_key=str(uuid4()),
                   expected_archive_sha256=expected.archive_sha256)
    return report, sources, expected, command


async def count(db):
    return await db.scalar(text("SELECT count(*) FROM payroll_annex_archives"))


@pytest.mark.parametrize("kind", ["d1", "d5", "d6"])
@pytest.mark.parametrize("mode", ["original", "new", "correction", "successor"])
async def test_commit_replay_unchanged_draft_and_scope(annex_engine, kind, mode):
    async with AsyncSession(annex_engine, expire_on_commit=False) as db:
        report, sources, preview, command = await prepare(db, kind, mode)
        independent = deepcopy(sources)
        with pytest.raises(ValueError):
            await retain(db, **dict(command, expected_archive_sha256="0" * 64), **sources)
        assert await count(db) == 0
        row = await retain(db, **command, **sources)
        await db.commit()
        assert row.id and row.created_at and row.actor_id == report.created_by
        assert row.report_id == report.id and row.company_id == sources["company_id"]
        assert row.request_key == command["request_key"] and sources == independent
        assert row.archive_sha256 == preview.archive_sha256 and bytes(row.content) == preview.content
        envelope = json.loads(row.content)
        assert row.xml_sha256 == sha256(b64decode(envelope["xml_base64"], validate=True)).hexdigest()
        assert envelope["document_type"] == ("correction" if mode == "successor" else mode)
        meta = envelope["preview"]
        assert meta["official_generation"] == "BLOCKED"
        assert meta["regulator_accepted"] is meta["statutory_mapping_approved"] is False
        if mode != "original":
            assert meta["original_positions"] == [2]
            assert meta["source_proof"]["original_sha256"] == sources["receipt"]["document_sha256"]
            assert ("succession_evidence_sha256" in meta["source_proof"]) == (mode == "successor")
            assert sources["receipt"]["content"] not in row.content
            if kind == "d1":
                assert meta["physical_totals"]["R01G20"] == "4400.00"
                assert meta["signed_reconciliation"]["usc_accrued"] == "0.00"
        await still_draft(db, report)
        target = dict(company_id=row.company_id, archive_id=row.id)

    async with AsyncSession(annex_engine, expire_on_commit=False) as db:
        restored = await load(db, **target)
        assert bytes(restored.content) == preview.content
        assert (await retain(db, **command, **independent)).id == restored.id
        assert await reconcile(db, **independent, archive_id=restored.id,
                               trusted_sha256=preview.archive_sha256) is True
        with pytest.raises(LookupError):
            await load(db, **dict(target, company_id=target["company_id"] + 100000))
        with pytest.raises(ValueError):
            await reconcile(db, **independent, archive_id=restored.id, trusted_sha256="f" * 64)
        with pytest.raises(ValueError):
            await retain(db, **dict(command, request_key=str(uuid4())), **independent)

        changed = deepcopy(independent)
        if mode == "original":
            changed["declaration"]["director_name"] = "Another synthetic declaration"
        else:
            changed["receipt"]["reference"] += "-another-reference"
        alternate = await create_draft_archive(db, **changed)
        assert alternate.archive_sha256 != preview.archive_sha256
        with pytest.raises(ValueError):
            await retain(db, **dict(command, expected_archive_sha256=alternate.archive_sha256), **changed)
        with pytest.raises(ValueError):
            await reconcile(db, **changed, archive_id=restored.id, trusted_sha256=preview.archive_sha256)
        assert await count(db) == 1
        assert bytes((await load(db, **target)).content) == preview.content
        await still_draft(db, await db.get(type(report), independent["report_id"]))


async def test_parallel_retries_and_actor_cannot_be_substituted(annex_engine):
    sessions = async_sessionmaker(annex_engine, expire_on_commit=False)
    async with sessions() as db:
        _, sources, preview, command = await prepare(db, "d1")
        other = await db.scalar(select(User.id).where(
            User.id != command["actor_id"], User.is_active.is_(True)).limit(1))
        assert other is not None

    async def writer():
        async with sessions() as db:
            row = await retain(db, **command, **deepcopy(sources))
            await db.commit()
            return row.id

    ids = await asyncio.wait_for(asyncio.gather(writer(), writer(), writer()), 30)
    assert len(set(ids)) == 1
    async with sessions() as db:
        with pytest.raises(ValueError):
            await retain(db, **dict(command, actor_id=other), **sources)
        assert await count(db) == 1
        row = await load(db, company_id=sources["company_id"], archive_id=ids[0])
        assert row.actor_id == command["actor_id"] and bytes(row.content) == preview.content


def rehash(values, *, packet_changes=None, preview_changes=None, scope_changes=None, xml_edit=None):
    packet = json.loads(values["content"])
    meta = packet["preview"]
    packet.update(packet_changes or {})
    meta.update(preview_changes or {})
    meta["draft_scope"].update(scope_changes or {})
    if xml_edit:
        old, replacement = xml_edit
        xml = b64decode(packet["xml_base64"], validate=True)
        assert old in xml
        xml = xml.replace(old, replacement)
        packet["xml_base64"] = b64encode(xml).decode("ascii")
        meta["document_sha256"] = sha256(xml).hexdigest()
        values = dict(values, xml_sha256=meta["document_sha256"])
    changed = json.dumps(packet, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()
    assert changed != bytes(values["content"])
    return dict(values, content=changed, archive_sha256=sha256(changed).hexdigest())


@pytest.mark.parametrize("kind", ["d1", "d5", "d6"])
async def test_direct_sql_rejects_resealed_false_scope_status_and_xml(annex_engine, kind):
    async with AsyncSession(annex_engine, expire_on_commit=False) as db:
        report, sources, preview, command = await prepare(db, kind)
        # Reuse the physical insert payload, without occupying its unique keys.
        savepoint = await db.begin_nested()
        sample = await retain(db, **command, **sources)
        table = sample.__table__
        original = {col.name: getattr(sample, col.name) for col in table.columns
                    if col.name not in {"id", "created_at"}}
        assert original["request_sha256"]
        await savepoint.rollback()
        # A successful unmodified insert rules out false positives from ACLs,
        # missing columns or a pre-existing duplicate.
        control = await db.begin_nested()
        await db.execute(table.insert().values(**original))
        assert await count(db) == 1
        await control.rollback()
        assert await count(db) == 0

        async def must_fail(values):
            with pytest.raises(DBAPIError) as failure:
                async with db.begin_nested():
                    await db.execute(table.insert().values(**values))
            assert failure.value.orig.sqlstate == "23514"

        for field in ("archive_sha256", "xml_sha256"):
            await must_fail(dict(original, **{field: "0" * 64}))
        for changes in (dict(company_id=sources["company_id"] + 1), dict(report_id=sources["report_id"] + 1),
                        dict(revision=999), dict(reporting_month="2026-08"), dict(kind="4df")):
            await must_fail(rehash(original, scope_changes=changes))
        for changes in (dict(official_generation="ALLOWED"), dict(statutory_mapping_approved=True),
                        dict(regulator_accepted=True), dict(structure_valid=False), dict(status="GENERATED")):
            await must_fail(rehash(original, preview_changes=changes))
        await must_fail(rehash(original, packet_changes={"untrusted": True}))
        for edit in (
            (b"DECLAR>", b"OTHER>"), (b"SYNTHETIC &lt;Company&gt;", b"Changed company"),
            (b"<HTIN>98765432", b"<HTIN>98765431"), (b"<PERIOD_MONTH>9", b"<PERIOD_MONTH>8"),
            (b"<C_DOC_SUB>10", b"<C_DOC_SUB>20"),
        ):
            await must_fail(rehash(original, xml_edit=edit))
        if kind == "d1":
            await must_fail(rehash(original, xml_edit=(b"<R01G20>4400.00", b"<R01G20>4400.01")))
        assert await count(db) == 0
        stored = await retain(db, **command, **sources)
        await db.commit()
        for sql in ("UPDATE payroll_annex_archives SET request_key='modified'",
                    "DELETE FROM payroll_annex_archives", "TRUNCATE TABLE payroll_annex_archives"):
            with pytest.raises(DBAPIError) as failure:
                async with db.begin_nested():
                    await db.execute(text(sql))
            assert failure.value.orig.sqlstate in ("23514", "42501")
        assert await count(db) == 1 and bytes((await load(
            db, company_id=sources["company_id"], archive_id=stored.id)).content) == preview.content
        await still_draft(db, report)


async def test_source_drift_retains_exact_history_and_distinct_new_revision(annex_engine):
    async with AsyncSession(annex_engine, expire_on_commit=False) as db:
        report, sources, preview, command = await prepare(db, "d5")
        first = await retain(db, **command, **sources)
        await db.commit()
        company = await db.get(Company, report.company_id)
        company.name = "Renamed synthetic company"
        await db.commit()
        original_id = first.id

    async with AsyncSession(annex_engine, expire_on_commit=False) as db:
        previous = await load(db, company_id=sources["company_id"], archive_id=original_id)
        assert bytes(previous.content) == preview.content
        replay = await retain(db, **command, **sources)
        assert replay.id == original_id and bytes(replay.content) == preview.content
        with pytest.raises(ValueError):
            await reconcile(db, **sources, archive_id=original_id, trusted_sha256=preview.archive_sha256)

        current = await db.get(type(report), sources["report_id"])
        next_draft = await create_payroll_regulatory_report(
            db, company_id=current.company_id, payroll_period_id=current.payroll_period_id,
            report_kind=current.report_kind, created_by=command["actor_id"])
        await db.commit()
        new_sources = dict(sources, report_id=next_draft.id)
        new_preview = await create_draft_archive(db, **new_sources)
        assert new_preview.archive_sha256 != preview.archive_sha256
        new_command = dict(command, expected_archive_sha256=new_preview.archive_sha256)
        with pytest.raises(ValueError):
            await retain(db, **new_command, **new_sources)
        assert await count(db) == 1
        new_command["request_key"] = str(uuid4())
        later = await retain(db, **new_command, **new_sources)
        await db.commit()
        assert later.id != original_id and bytes(later.content) == new_preview.content
        assert bytes((await load(db, company_id=current.company_id, archive_id=original_id)).content) == preview.content
        assert await count(db) == 2
        await still_draft(db, current)
        await still_draft(db, next_draft)

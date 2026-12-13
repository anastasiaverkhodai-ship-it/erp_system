"""Public-schema archive under the isolated cluster's restricted application role.

The owner prepares synthetic draft sources. Only legacy source reads and column
locks are granted inside an outer transaction. The new archive, its sequence
and its trigger receive no test grants. All source rows and ACL changes roll back.
"""
import os
from pathlib import Path
import re

import pytest
from sqlalchemy import text
from sqlalchemy.engine import make_url
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine
from sqlalchemy.pool import NullPool

from app.services.payroll_annex_retention import load, reconcile, retain
from test_payroll_annex_retention_postgresql import prepare
from test_payroll_psp_cutover_migration_postgresql import _SCRIPT, _change
from test_payroll_tax_policy_correction_migration_postgresql import _acl, _head, _identity, _urls


pytestmark = [pytest.mark.asyncio, pytest.mark.skipif(
    os.environ.get("RUN_POSTGRES_E2E") != "1", reason="Disposable migrated PostgreSQL required")]


def _isolated_urls():
    runtime = make_url(os.environ["DATABASE_URL"])
    if "host" not in runtime.query:
        return _urls()
    # Dedicated socket-only runner. Never replace the login on a remote URL.
    host = Path(os.environ["PGHOST"])
    assert re.fullmatch(r"erp_r3_copy_[0-9a-f]{16}", runtime.database or "")
    assert runtime.database == os.environ["PGDATABASE"]
    assert runtime.drivername == "postgresql+asyncpg" and runtime.username == "erp_user"
    assert runtime.host is runtime.port is runtime.password is None
    assert runtime.query == {"host": str(host), "port": os.environ["PGPORT"]}
    assert host.is_absolute() and host.resolve() == host and host.name.startswith("p13cluster_")
    assert host.is_dir() and not host.stat().st_mode & 0o077
    assert os.environ["PGUSER"] == "anastasia"
    return runtime, runtime.set(username="anastasia")


async def _check_archive_access(conn):
    owned = await conn.scalar(text("""
        SELECT count(*) FROM pg_class c
         WHERE c.oid IN ('public.payroll_annex_archives'::regclass,
                         'public.payroll_annex_archives_id_seq'::regclass)
           AND NOT pg_has_role('erp_user',c.relowner,'MEMBER')
    """))
    assert owned == 2
    triggers = (await conn.execute(text("""
        SELECT t.tgname FROM pg_trigger t JOIN pg_proc p ON p.oid=t.tgfoid
         WHERE t.tgrelid='public.payroll_annex_archives'::regclass
           AND t.tgenabled='O' AND NOT t.tgisinternal AND NOT p.prosecdef
           AND p.oid='public.erp_annex_archive_guard()'::regprocedure
           AND NOT pg_has_role('erp_user',p.proowner,'MEMBER')
    """))).scalars().all()
    assert sorted(triggers) == ["payroll_annex_archive_immutable", "payroll_annex_archive_insert"]
    assert await conn.scalar(text("""
        SELECT has_table_privilege('erp_user','public.payroll_annex_archives','SELECT')
          AND NOT has_table_privilege('erp_user','public.payroll_annex_archives',
                                      'INSERT,UPDATE,DELETE,TRUNCATE,TRIGGER,REFERENCES')
          AND NOT has_any_column_privilege('erp_user','public.payroll_annex_archives','UPDATE')
          AND NOT has_sequence_privilege('erp_user','public.payroll_annex_archives_id_seq',
                                         'USAGE,SELECT,UPDATE')
    """))
    inserts = (await conn.execute(text("""
        SELECT attname FROM pg_attribute WHERE attrelid='public.payroll_annex_archives'::regclass
          AND attnum > 0 AND NOT attisdropped
          AND has_column_privilege('erp_user',attrelid,attnum,'INSERT')
    """))).scalars().all()
    assert set(inserts) == {"company_id", "report_id", "actor_id", "request_key", "request_sha256",
                            "archive_sha256", "xml_sha256", "content"}


async def _source_permissions(conn):
    # SELECT FOR UPDATE / SHARE requires UPDATE on at least one source column.
    # No payloads or source identities are written under the runtime role.
    await conn.execute(text("""
        GRANT SELECT (id,name,edrpou,is_active), UPDATE (id) ON public.companies TO erp_user
    """))
    await conn.execute(text("GRANT SELECT (id,is_active), UPDATE (id) ON public.users TO erp_user"))
    await conn.execute(text("""
        GRANT SELECT (id,company_id,status,year,month,start_date,end_date), UPDATE (id)
        ON public.payroll_periods TO erp_user
    """))
    await conn.execute(text("""
        GRANT SELECT (id,company_id,status,report_kind,revision,payroll_period_id,generated_by,generated_at),
              UPDATE (id) ON public.payroll_regulatory_reports TO erp_user
    """))
    await conn.execute(text("""
        GRANT SELECT (id,company_id,payroll_regulatory_report_id)
        ON public.payroll_regulatory_report_rows TO erp_user
    """))


async def test_migrated_annex_runtime_access_and_history_preservation():
    runtime_url, owner_url = _isolated_urls()
    runtime = create_async_engine(runtime_url, poolclass=NullPool)
    owner = create_async_engine(owner_url, poolclass=NullPool)
    migration = _SCRIPT.get_revision("p13annex261213").module
    try:
        # Confirm effective privileges on an independent runtime login, before any fixture grants.
        async with runtime.connect() as app:
            await _identity(app, runtime_url.database, "erp_user")
            assert await app.scalar(text("""
                SELECT NOT (rolsuper OR rolcreaterole OR rolbypassrls)
                FROM pg_roles WHERE rolname=current_user
            """))
            await _check_archive_access(app)
            before = await app.scalar(text("SELECT count(*) FROM public.payroll_annex_archives"))

        async with owner.connect() as conn:
            await _identity(conn, runtime_url.database, "anastasia")
            if "host" in runtime_url.query:
                assert await conn.scalar(text("SHOW listen_addresses")) == ""
                assert await conn.scalar(text("SHOW data_directory")) == str(Path(os.environ["PGHOST"]) / "pg")
            acl = await _acl(conn)
            head = await _head(conn)
            assert head == [_SCRIPT.get_current_head()]
            await conn.rollback()
            outer = await conn.begin()
            try:
                await conn.execute(text("SET LOCAL search_path = public, pg_temp"))
                async with AsyncSession(conn, join_transaction_mode="create_savepoint",
                                        expire_on_commit=False) as seed:
                    report, sources, expected, command = await prepare(seed, "d1")
                    await seed.commit()
                await conn.execute(text("SET CONSTRAINTS ALL IMMEDIATE"))
                await _source_permissions(conn)
                await conn.execute(text("SET LOCAL ROLE erp_user"))
                await _identity(conn, runtime_url.database, "erp_user")
                await _check_archive_access(conn)
                async with AsyncSession(conn, join_transaction_mode="create_savepoint",
                                        expire_on_commit=False) as db:
                    record = await retain(db, **command, **sources)
                    archive_id = record.id
                    assert record.archive_sha256 == expected.archive_sha256
                    assert record.actor_id == command["actor_id"] and record.report_id == report.id
                    await db.commit()
                    assert (await retain(db, **command, **sources)).id == archive_id
                    restored = await load(db, company_id=report.company_id, archive_id=archive_id)
                    assert bytes(restored.content) == expected.content
                    assert await reconcile(db, archive_id=archive_id, trusted_sha256=expected.archive_sha256,
                                           **sources)
                    await db.commit()
                for statement in (
                    "UPDATE public.payroll_annex_archives SET request_key='sentinel' WHERE id=:id",
                    "DELETE FROM public.payroll_annex_archives WHERE id=:id",
                ):
                    with pytest.raises(DBAPIError) as failure:
                        async with conn.begin_nested():
                            await conn.execute(text(statement), {"id": archive_id})
                    assert failure.value.orig.sqlstate == "42501"
                await conn.execute(text("RESET ROLE"))
                with pytest.raises(DBAPIError, match="Cannot remove annex archive history") as denied:
                    async with conn.begin_nested():
                        await _change(conn, migration.downgrade)
                assert denied.value.orig.sqlstate == "23514"
                assert await conn.scalar(text("""
                    SELECT content FROM public.payroll_annex_archives WHERE id=:id
                """), {"id": archive_id}) == expected.content
            finally:
                await outer.rollback()
            assert await _acl(conn) == acl and await _head(conn) == head
            await _check_archive_access(conn)
            assert await conn.scalar(text("SELECT count(*) FROM public.payroll_annex_archives")) == before
            assert not await conn.scalar(text("""
                SELECT EXISTS(SELECT 1 FROM public.companies WHERE id=:id)
            """), {"id": report.company_id})
    finally:
        await runtime.dispose()
        await owner.dispose()

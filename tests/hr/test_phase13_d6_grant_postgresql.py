"""Verify D6 runtime read access on a real isolated copy."""

import os
from pathlib import Path

import pytest
from alembic.config import Config
from alembic.script import ScriptDirectory
from sqlalchemy import text
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import create_async_engine

from app.core.config import settings


def _repository_head():
    script = ScriptDirectory.from_config(Config(str(Path(__file__).resolve().parents[2] / "alembic.ini")))
    heads = script.get_heads()
    assert len(heads) == 1, f"Expected exactly one repository head, found {heads!r}"
    ancestry = {revision.revision for revision in script.iterate_revisions(heads[0], "base")}
    assert "p13d6grant261105" in ancestry, "D6 access migration is missing from this head"
    return heads[0]


@pytest.mark.asyncio
async def test_d6_runtime_select_permissions():
    assert os.environ.get("RUN_POSTGRES_E2E") == "1"

    url = make_url(settings.database_url)

    assert url.database
    assert url.database.startswith("erp_r3_copy_")
    assert url.database != "erp_db"
    assert url.username == "erp_user"

    expected_head = _repository_head()
    engine = create_async_engine(url)

    try:
        async with engine.connect() as conn:
            row = (
                await conn.execute(
                    text("""
                        SELECT
                            current_database(),
                            current_user,
                            has_table_privilege(
                                current_user,
                                'public.payroll_d6_evidence',
                                'SELECT'
                            ),
                            has_table_privilege(
                                current_user,
                                'public.payroll_d6_evidence_reviews',
                                'SELECT'
                            ),
                            pg_has_role(
                                current_user,
                                'erp_snapshot_owner',
                                'MEMBER'
                            )
                    """)
                )
            ).one()

            assert row[0] == url.database
            assert row[1] == "erp_user"
            assert row[2] is True
            assert row[3] is True
            assert row[4] is False

            # Schema version is maintenance metadata. Keep it inaccessible to
            # the runtime role and compare identities before reading it.
            observer = make_url(os.environ["ERP_TEST_OBSERVER_DATABASE_URL"])
            assert observer.database == url.database
            assert observer.username == "anastasia"
            assert observer.host in (None, "localhost", "127.0.0.1", "::1")
            assert (url.port or 5432) == (observer.port or 5432)
            assert dict(url.query) == dict(observer.query)
            inspector = create_async_engine(observer)
            try:
                async with inspector.connect() as control:
                    await control.execute(text("SET TRANSACTION READ ONLY"))
                    assert await control.scalar(text("SELECT current_user")) == observer.username
                    # A different cluster or DB must never satisfy the head check.
                    backend = await conn.scalar(text("SELECT pg_backend_pid()"))
                    assert await control.scalar(text(
                        "SELECT count(*) FROM pg_stat_activity WHERE pid=:pid "
                        "AND datname=current_database() AND usename='erp_user'"
                    ), {"pid": backend}) == 1
                    assert await control.scalar(text("SELECT current_database()")) == url.database
                    versions = await control.scalars(text("SELECT version_num FROM public.alembic_version"))
                    assert versions.all() == [expected_head]
            finally:
                await inspector.dispose()

            # Real SELECTs, rather than only catalog checks.
            await conn.execute(
                text("""
                    SELECT id
                    FROM public.payroll_d6_evidence
                    LIMIT 1
                """)
            )

            await conn.execute(
                text("""
                    SELECT id
                    FROM public.payroll_d6_evidence_reviews
                    LIMIT 1
                """)
            )

            await conn.rollback()
    finally:
        await engine.dispose()

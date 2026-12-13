"""Shared isolated source-proof schema with the actual c026 history guards.

Service/source proof only: full migration and ownership integration is tested
separately on fresh migration-owned databases. Never grants on public tables.
"""
import os
import importlib.util
from pathlib import Path

import pytest_asyncio
from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy import text
from sqlalchemy.engine import make_url
from app.core.config import settings
from test_employee_foundation import employee_engine

@pytest_asyncio.fixture
async def payroll_source_proof_engine(employee_engine):
    # Install the production migration's exact historical mutation guards in
    # the disposable schema; metadata.create_all alone does not install them.
    url = make_url(str(settings.database_url))
    assert os.environ.get("RUN_POSTGRES_E2E") == "1"
    if "host" in url.query:
        from payroll_migrated_evidence_fixtures import require_private_socket
        require_private_socket(url, make_url(os.environ["ERP_TEST_OBSERVER_DATABASE_URL"]))
    else:
        assert url.host in ("localhost", "127.0.0.1", "::1")
    assert (url.database or "").startswith("erp_r3_copy_")
    assert url.username == "erp_user"
    path = Path(__file__).resolve().parents[2] / (
        "alembic/versions/13d4a7b8c026_payroll_historical_source_freeze.py"
    )
    spec = importlib.util.spec_from_file_location("historical_freeze_fixture", path)
    migration = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(migration)

    async with employee_engine.begin() as conn:
        assert await conn.scalar(text("SELECT current_database()")) == url.database
        assert await conn.scalar(text("SELECT current_user")) == "erp_user"
        schema = await conn.scalar(text("SELECT current_schema()"))
        assert schema.startswith("test_employee_")
        assert await conn.scalar(text("SHOW search_path")) == schema
        assert await conn.scalar(text(
            "SELECT pg_get_userbyid(relowner) = current_user "
            "AND has_table_privilege(current_user, oid, 'INSERT') "
            "FROM pg_class WHERE oid = 'companies'::regclass"
        ))

        def install(connection):
            with Operations.context(MigrationContext.configure(connection)):
                migration.upgrade()

        await conn.run_sync(install)
        assert await conn.scalar(text(
            "SELECT count(*) FROM pg_trigger t "
            "JOIN pg_class c ON c.oid = t.tgrelid "
            "JOIN pg_namespace n ON n.oid = c.relnamespace "
            "WHERE n.nspname = current_schema() AND NOT t.tgisinternal "
            "AND t.tgenabled = 'O' AND t.tgname LIKE '%_history_freeze'"
        )) == len(migration.PROTECTED_TABLES)
        # Check every table/sequence used by these fixtures resolves locally.
        assert await conn.scalar(text(
            "SELECT bool_and(pg_get_userbyid(c.relowner) = current_user) "
            "FROM pg_class c JOIN pg_namespace n ON n.oid=c.relnamespace "
            "WHERE n.nspname=current_schema() AND c.relkind IN ('r','p','S')"
        ))
        for table in migration.PROTECTED_TABLES:
            assert await conn.scalar(text(
                "SELECT count(*) FROM pg_trigger t "
                "WHERE t.tgrelid=to_regclass(:table) "
                "AND t.tgname=:trigger AND t.tgenabled='O'"
            ), {"table": table, "trigger": migration._trigger_name(table)}) == 1
    yield employee_engine



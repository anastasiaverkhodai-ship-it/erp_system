"""Supplement the scoped 23.3 payroll fixture just for the API role and cash report."""
import os

import pytest_asyncio
from sqlalchemy import text
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import create_async_engine
from sqlalchemy.pool import NullPool

from tests.hr.payroll_migrated_evidence_fixtures import require_private_socket


@pytest_asyncio.fixture
async def finance_sessions(sessions):
    # The outer payroll fixture checks the entire database ACL again after teardown.
    runtime = make_url(os.environ["DATABASE_URL"])
    observer = make_url(os.environ["ERP_TEST_OBSERVER_DATABASE_URL"])
    directory = require_private_socket(runtime, observer)
    engine = create_async_engine(observer, poolclass=NullPool)
    undo = []
    try:
        async with engine.begin() as conn:
            assert await conn.scalar(text("select current_database()")) == runtime.database
            assert await conn.scalar(text("show data_directory")) == str(directory / "pg")
            assert not await conn.scalar(text("show listen_addresses"))
            assert await conn.scalar(text("select version_num from alembic_version")) == "p21ex261214"
            for table in ("user_companies", "user_company_roles", "role_permissions", "permissions", "roles",
                          "documents", "opening_balances"):
                read_only = table in ("documents", "opening_balances")
                for op in (("SELECT",) if read_only else ("SELECT", "INSERT")):
                    if not await conn.scalar(text("select has_table_privilege('erp_user', :t, :p)"),
                                             {"t": table, "p": op}):
                        await conn.execute(text(f"GRANT {op} ON public.{table} TO erp_user"))
                        undo.append(f"REVOKE {op} ON public.{table} FROM erp_user")
                if table in ("permissions", "roles"):
                    seq = await conn.scalar(text("select pg_get_serial_sequence(:t,'id')"), {"t": table})
                    if seq and not await conn.scalar(text(
                            "select has_sequence_privilege('erp_user',:s,'USAGE')"), {"s": seq}):
                        assert seq == "public." + table + "_id_seq"
                        await conn.execute(text(f"GRANT USAGE ON SEQUENCE {seq} TO erp_user"))
                        undo.append(f"REVOKE USAGE ON SEQUENCE {seq} FROM erp_user")
        try:
            yield sessions
        finally:
            async with engine.begin() as conn:
                for command in reversed(undo):
                    await conn.execute(text(command))
    finally:
        await engine.dispose()

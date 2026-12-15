"""Only the private, fully migrated PostgreSQL cluster used by the integration suite."""
import os

import pytest_asyncio
from sqlalchemy import text
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import create_async_engine
from sqlalchemy.pool import NullPool

from tests.hr.payroll_migrated_evidence_fixtures import require_private_socket


@pytest_asyncio.fixture(scope="module", autouse=True)
async def export_runtime(_profit_runtime):
    observer = make_url(os.environ["ERP_TEST_OBSERVER_DATABASE_URL"])
    directory = require_private_socket(_profit_runtime, observer)
    owner = create_async_engine(observer, poolclass=NullPool)
    undo = []
    try:
        async with owner.begin() as conn:
            assert await conn.scalar(text("select current_database()")) == _profit_runtime.database
            assert await conn.scalar(text("show data_directory")) == str(directory / "pg")
            assert not await conn.scalar(text("show listen_addresses"))
            assert await conn.scalar(text("select version_num from alembic_version")) == "p21ex261214"
            for table in ("company_vat_policies", "vat_declarations", "vat_declaration_export_artifacts"):
                for op in ("SELECT", "INSERT"):
                    if not await conn.scalar(text("SELECT has_table_privilege('erp_user', :t, :p)"),
                                             {"t": table, "p": op}):
                        await conn.execute(text(f"GRANT {op} ON public.{table} TO erp_user"))
                        undo.append(f"REVOKE {op} ON public.{table} FROM erp_user")
                seq = await conn.scalar(text("SELECT pg_get_serial_sequence(:t,'id')"), {"t": table})
                if seq and not await conn.scalar(text(
                        "SELECT has_sequence_privilege('erp_user',:s,'USAGE')"), {"s": seq}):
                    assert seq == "public." + table + "_id_seq"
                    await conn.execute(text(f"GRANT USAGE ON SEQUENCE {seq} TO erp_user"))
                    undo.append(f"REVOKE USAGE ON SEQUENCE {seq} FROM erp_user")
            for column in ("name", "vat_number", "edrpou"):
                if not await conn.scalar(text(
                        "SELECT has_column_privilege('erp_user','companies',:col,'UPDATE')"), {"col": column}):
                    await conn.execute(text(f"GRANT UPDATE ({column}) ON public.companies TO erp_user"))
                    undo.append(f"REVOKE UPDATE ({column}) ON public.companies FROM erp_user")
        try:
            yield
        finally:
            async with owner.begin() as conn:
                for command in reversed(undo):
                    await conn.execute(text(command))
    finally:
        await owner.dispose()

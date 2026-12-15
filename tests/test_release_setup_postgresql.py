"""Run alone on a freshly migrated private-socket cluster, before any company exists."""
from contextlib import asynccontextmanager
import os
from pathlib import Path
import secrets
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from sqlalchemy import text
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine
from sqlalchemy.pool import NullPool

from app.services import exchange
from scripts.release_setup import SetupError, load_profile, provision
from test_profit_tax_postgresql import api
from tests.hr.payroll_migrated_evidence_fixtures import require_private_socket

EXAMPLE = Path(__file__).resolve().parents[1] / "docs/release_setup.example.json"
READ = """users companies user_companies user_roles user_company_roles role_permissions permissions
roles accounts products warehouses counterparties""".split()


@asynccontextmanager
async def _empty_installation():
    if os.getenv("RUN_POSTGRES_E2E") != "1":
        pytest.skip("Disposable PostgreSQL required")
    runtime = make_url(os.environ["DATABASE_URL"])
    observer = make_url(os.environ["ERP_TEST_OBSERVER_DATABASE_URL"])
    directory = require_private_socket(runtime, observer)
    owner = create_async_engine(observer, poolclass=NullPool, hide_parameters=True)
    reader = create_async_engine(runtime, poolclass=NullPool, hide_parameters=True)
    undo = []
    try:
        async with owner.begin() as conn:
            assert await conn.scalar(text("select current_database()")) == runtime.database
            assert await conn.scalar(text("show data_directory")) == str(directory / "pg")
            assert not await conn.scalar(text("show listen_addresses"))
            assert await conn.scalar(text("select version_num from alembic_version")) == "p21ex261214"
            for table in READ:
                if not await conn.scalar(text("select has_table_privilege('erp_user', :t, 'SELECT')"), {"t": table}):
                    await conn.execute(text(f"GRANT SELECT ON public.{table} TO erp_user"))
                    undo.append(f"REVOKE SELECT ON public.{table} FROM erp_user")
        try:
            async with AsyncSession(reader) as db:
                assert await db.scalar(text("select current_user")) == "erp_user"
                yield owner, db, runtime.database
        finally:
            async with owner.begin() as conn:
                for command in reversed(undo):
                    await conn.execute(text(command))
    finally:
        await reader.dispose()
        await owner.dispose()


async def _snapshot(owner):
    async with owner.connect() as conn:
        return (await conn.execute(text("""
            select (select count(*) from users), (select count(*) from companies),
                   (select count(*) from user_roles), (select count(*) from user_company_roles),
                   (select count(*) from products), (select count(*) from warehouses),
                   (select count(*) from counterparties), (select count(*) from exchange_files),
                   (select count(*) from journal_entries), (select count(*) from stock_ledger),
                   (select count(*) from roles), (select count(*) from permissions),
                   (select count(*) from role_permissions), (select count(*) from accounts),
                   (select count(*) from accounting_rules)
        """))).one()


@pytest.mark.asyncio
async def test_empty_install_failure_rollback_owner_login_and_replay():
    async with _empty_installation() as (owner, db, database):
        initial = await _snapshot(owner)
        assert initial[:10] == (0,) * 10
        profile = load_profile(EXAMPLE)
        password = secrets.token_urlsafe(27)
        args = profile, password, os.environ["ERP_TEST_OBSERVER_DATABASE_URL"], database
        real_create = exchange.create

        async def fail_after_import(*args):
            await real_create(*args)
            raise RuntimeError("interrupted after import")

        with patch.object(exchange, "create", fail_after_import), pytest.raises(RuntimeError, match="interrupted"):
            await provision(*args)
        assert await _snapshot(owner) == initial

        ids = await provision(*args)
        final = await _snapshot(owner)
        assert final[:10] == (1, 1, 0, 1, 1, 1, 1, 1, 0, 0)
        assert final[-2] > 0 and final[-1] > 0
        with pytest.raises(SetupError, match="вже містить"):
            await provision(*args)
        assert await _snapshot(owner) == final

        cid = ids["company_id"]
        url = "https://example.test/api/v1/"
        async with api(db, SimpleNamespace(id=cid), None) as client:
            login = url + "auth/login"
            email = profile.owner.email
            assert (await client.post(login, json={"email": email, "password": "unrelated"})).status_code == 401
            response = await client.post(login, json={"email": email, "password": password})
            assert response.status_code == 200
            client.headers["Authorization"] = "Bearer " + response.json()["access_token"]
            assert (await client.get(url + "auth/me")).json()["id"] == ids["user_id"]
            companies = url + "companies/"
            assert [r["id"] for r in (await client.get(companies)).json()] == [cid]
            assert (await client.get(companies + str(cid))).status_code == 200
            assert (await client.get(companies + str(cid + 1))).status_code == 403
            assert (await client.post(companies, json={"name": "Інша компанія"})).status_code == 403
            for path, key, value in [("products", "sku", "T-01"), ("warehouses", "name", "Основний склад"),
                                     ("counterparties", "edrpou", "00000002")]:
                result = await client.get(companies + f"{cid}/{path}")
                assert result.status_code == 200, (path, result.status_code)
                assert [row[key] for row in result.json()] == [value]
        assert await _snapshot(owner) == final

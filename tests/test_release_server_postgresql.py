"""Pilot diagnostics on an isolated migrated cluster. No external database fallback."""
import asyncio
import json
import os
import secrets
import sys
from pathlib import Path

import pytest
from httpx import AsyncClient, AsyncHTTPTransport
from sqlalchemy import text
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import create_async_engine
from sqlalchemy.pool import NullPool

from app.release import diagnose, migration_head
from tests.hr.payroll_migrated_evidence_fixtures import require_private_socket


@pytest.mark.asyncio
async def test_readiness_role_grants_and_schema():
    if os.environ.get("RUN_POSTGRES_E2E") != "1":
        pytest.skip("Private migrated PostgreSQL required")
    runtime = make_url(os.environ["DATABASE_URL"])
    observer = make_url(os.environ["ERP_TEST_OBSERVER_DATABASE_URL"])
    directory = require_private_socket(runtime, observer)
    owner = create_async_engine(observer, poolclass=NullPool)
    pilot_name = "erp_probe_" + secrets.token_hex(8)
    url = runtime.set(username=pilot_name)
    probe = create_async_engine(url, poolclass=NullPool)
    normal = create_async_engine(runtime, poolclass=NullPool)
    created = False
    try:
        head = migration_head()
        async with owner.begin() as conn:
            assert await conn.scalar(text("select current_database()")) == runtime.database
            assert await conn.scalar(text("show data_directory")) == str(directory / "pg")
            assert not await conn.scalar(text("show listen_addresses"))
            assert await conn.scalar(text("select version_num from public.alembic_version")) == head
            await conn.execute(text(f"CREATE ROLE {pilot_name} LOGIN NOINHERIT NOSUPERUSER NOCREATEDB "
                                    "NOCREATEROLE NOREPLICATION NOBYPASSRLS"))
        created = True
        assert await diagnose(owner, head) == "unsafe_database_role_or_target"
        if await _owns_database(normal):
            assert await diagnose(normal, head) == "unsafe_database_role_or_target"
        assert await diagnose(probe, head) == "migration_unverified"
        async with owner.begin() as conn:
            await conn.execute(text(f"GRANT SELECT ON public.alembic_version TO {pilot_name}"))
        assert await diagnose(probe, head) is None
        assert await diagnose(probe, "wrong-version") == "migration_unverified"
        env = dict(PATH=os.environ["PATH"], HOME=str(directory), JWT_SECRET=secrets.token_urlsafe(48),
                   DATABASE_URL=url.render_as_string(hide_password=False))
        child = await asyncio.create_subprocess_exec(
            sys.executable, "-B", "-m", "scripts.release_server", "--check",
            cwd=Path(__file__).resolve().parents[1], env=env,
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
        out, err = await asyncio.wait_for(child.communicate(), timeout=40)
        assert env["JWT_SECRET"].encode() not in out + err
        assert b"SELECT " not in out + err and b"asyncpg://" not in out + err
        assert child.returncode == 0 and json.loads(out) == {"status": "ready"}
        await _served_probe(env, directory, owner, pilot_name)
    finally:
        await normal.dispose()
        await probe.dispose()
        try:
            if created:
                async with owner.begin() as conn:
                    await conn.execute(text(f"REVOKE SELECT ON public.alembic_version FROM {pilot_name}"))
                    await conn.execute(text(f"DROP ROLE {pilot_name}"))
        finally:
            await owner.dispose()


async def _owns_database(engine):
    async with engine.connect() as conn:
        return await conn.scalar(text("SELECT pg_get_userbyid(datdba) = current_user FROM pg_database "
                                      "WHERE datname=current_database()"))


async def _served_probe(env, directory, owner, pilot_name):
    path = directory / "erp.sock"
    private = secrets.token_urlsafe()
    child = await asyncio.create_subprocess_exec(
        sys.executable, "-B", "-m", "scripts.release_server", "--socket", str(path),
        cwd=Path(__file__).resolve().parents[1], env=env,
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
    try:
        start = await asyncio.wait_for(child.stdout.readline(), timeout=40)
        assert json.loads(start) == {"status": "listening", "transport": "unix"}
        assert path.is_socket() and path.stat().st_mode & 0o777 == 0o600
        async with AsyncClient(transport=AsyncHTTPTransport(uds=str(path)),
                               base_url="http://localhost", timeout=10) as client:
            assert (await client.get("/health")).json() == {"status": "ok"}
            assert (await client.get("/ready")).json() == {"status": "ready"}
            assert (await client.get("/app")).status_code == 200
            assert (await client.post("/api/v1/auth/register", json={})).status_code == 404
            bad = await client.post("/api/v1/auth/login", params={"trace": private},
                                    json={"email": private, "password": private})
            assert bad.status_code == 422 and private not in bad.text
            async with owner.begin() as conn:
                await conn.execute(text(f"REVOKE SELECT ON public.alembic_version FROM {pilot_name}"))
            failed = await client.get("/ready")
            assert failed.status_code == 503 and failed.json() == {"status": "unavailable"}
            assert (await client.get("/health")).status_code == 200
            async with owner.begin() as conn:
                await conn.execute(text(f"GRANT SELECT ON public.alembic_version TO {pilot_name}"))
            assert (await client.get("/ready")).json() == {"status": "ready"}
    finally:
        if child.returncode is None:
            child.terminate()
        try:
            out, err = await asyncio.wait_for(child.communicate(), timeout=12)
        except asyncio.TimeoutError:
            child.kill()
            await child.wait()
            raise
    assert not path.exists()
    for secret in (env["JWT_SECRET"], private, "SELECT ", "asyncpg://", "Traceback"):
        assert secret.encode() not in start + out + err

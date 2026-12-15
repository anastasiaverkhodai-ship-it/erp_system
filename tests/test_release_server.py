"""Offline release checks. No TCP listener, database or credentials required."""
import json
import os
from pathlib import Path
import secrets
import subprocess
import sys

from fastapi import FastAPI, HTTPException
from httpx import ASGITransport, AsyncClient
import pytest
from sqlalchemy.engine import URL

from app import release
from scripts.release_server import arguments


def _env(**changes):
    return {"DATABASE_URL": URL.create("postgresql+asyncpg", username="pilot",
                                       password=secrets.token_urlsafe(), host="127.0.0.1",
                                       database="local").render_as_string(hide_password=False),
            "JWT_SECRET": secrets.token_urlsafe(48), **changes}


def test_only_loopback_and_private_socket_configuration(tmp_path):
    assert release.validate_environment(_env()).host == "127.0.0.1"
    path = tmp_path.resolve()
    path.chmod(0o700)
    env = _env(DATABASE_URL=f"postgresql+asyncpg://pilot@/local?host={path}&port=5432")
    assert release.validate_environment(env).query["host"] == str(path)
    path.chmod(0o750)
    with pytest.raises(release.ReleaseError):
        release.validate_environment(env)


@pytest.mark.parametrize("value", [
    "", "sqlite:///local.db", "postgresql+asyncpg://u@127.0.0.1/db",
    "postgresql+asyncpg://u:x@server.example/db", "postgresql+asyncpg://u:x@0.0.0.0/db",
    "postgresql+asyncpg://u:x@localhost/db?host=remote", "postgresql+asyncpg://u@/db?host=/tmp",
    "postgresql+asyncpg://u:x@localhost/db?port=42&port=44",
    "postgresql+asyncpg://u:x@localhost:65536/db", "postgresql+asyncpg://u:x@localhost/db?ssl=disable",
])
def test_local_database_only(value):
    with pytest.raises(release.ReleaseError, match="invalid_local_database"):
        release.validate_environment(_env(DATABASE_URL=value))


@pytest.mark.parametrize("change", [
    {"JWT_SECRET": ""}, {"JWT_SECRET": "A" * 50}, {"jwt_secret": "duplicate"},
    {"JWT_ALGORITHM": "none"}, {"ACCESS_TOKEN_EXPIRE_MINUTES": "-1"}, {"REFRESH_TOKEN_EXPIRE_DAYS": "0"},
])
def test_missing_or_ambiguous_signature_settings(change):
    with pytest.raises(release.ReleaseError):
        release.validate_environment(_env(**change))


@pytest.mark.parametrize("flags", [["--check", "--port", "80"], ["--port", "65536"], ["--port", "-1"],
                                   ["--host", "0.0.0.0"], ["--socket", "/tmp/file", "--port", "0"]])
def test_no_public_listener_or_conflicting_modes(flags):
    with pytest.raises(release.ReleaseError):
        arguments(flags)


def test_cli_error_does_not_dump_database_url_or_secret():
    env = _env(PATH=os.environ["PATH"], JWT_ALGORITHM="rejected")
    run = subprocess.run([sys.executable, "-B", "-m", "scripts.release_server", "--check"],
                         env=env, cwd=Path(__file__).resolve().parents[1], capture_output=True, timeout=15)
    assert run.returncode == 1
    assert json.loads(run.stdout) == {"status": "unavailable", "reason": "invalid_signing_settings"}
    assert env["DATABASE_URL"].encode() not in run.stdout + run.stderr
    assert env["JWT_SECRET"].encode() not in run.stdout + run.stderr


@pytest.mark.asyncio
async def test_ready_is_live_and_does_not_disclose_diagnostics(monkeypatch):
    outcomes = iter((None, "unsafe_database_role_or_target", "migration_unverified", "database_unavailable", None))

    async def probe(engine, head):
        return next(outcomes)

    monkeypatch.setattr(release, "diagnose", probe)
    transport = ASGITransport(app=release.Pilot(FastAPI(), None, None))
    async with AsyncClient(transport=transport, base_url="http://localhost") as client:
        for code in (200, 503, 503, 503, 200):
            result = await client.get("/ready")
            assert result.status_code == code and result.headers["cache-control"] == "no-store"
            assert result.json() == {"status": "ready" if code == 200 else "unavailable"}
        assert (await client.get("/ready", headers={"host": "public.example"})).status_code == 400
        assert (await client.post("/ready")).status_code == 405


@pytest.mark.asyncio
async def test_derived_and_unhandled_errors_cannot_echo_tokens_or_sql():
    probe = FastAPI()
    secret = secrets.token_urlsafe()

    @probe.get("/broken")
    async def broken():
        raise ValueError(f"SELECT token {secret}")

    @probe.get("/handled")
    async def handled():
        raise HTTPException(409, f"SELECT token {secret}", headers={"X-Debug": secret})

    @probe.get("/validated")
    async def validated(token: int):
        return token

    transport = ASGITransport(app=release.Pilot(probe, None, None))
    async with AsyncClient(transport=transport, base_url="http://localhost") as client:
        for path, code in (("/broken", 500), ("/handled", 409), ("/validated", 422)):
            result = await client.get(path, params={"token": secret})
            assert result.status_code == code
            assert secret not in result.text + str(result.headers) and "SELECT" not in result.text
            assert result.headers["cache-control"] == "no-store"


@pytest.mark.asyncio
async def test_pilot_disables_public_registration_and_docs_without_mutating_development():
    from app.main import app

    pilot = ASGITransport(app=release.Pilot(app, None, None))
    async with AsyncClient(transport=pilot, base_url="http://127.0.0.1:8765") as client:
        for path in ("/docs", "/docs/", "/docs/oauth2-redirect", "/openapi.json", "/redoc"):
            assert (await client.get(path)).status_code == 404
        for path in ("/api/v1/auth/register", "/api/v1/auth/register/"):
            assert (await client.post(path, json={})).status_code == 404
        assert (await client.get("/health")).json() == {"status": "ok"}
        assert (await client.get("/app")).status_code == 200
        assert (await client.get("/api/v1/desk/access")).status_code == 401
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://localhost") as client:
        assert (await client.get("/docs")).status_code == 200
        assert (await client.post("/api/v1/auth/register", json={})).status_code == 422

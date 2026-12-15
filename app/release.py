"""Loopback pilot boundary. Importing it does not load application settings or open a database."""
from __future__ import annotations

import asyncio
import os
from pathlib import Path
import stat

from alembic.script import ScriptDirectory
from sqlalchemy import text
from sqlalchemy.engine import make_url
from starlette.responses import JSONResponse


class ReleaseError(ValueError):
    """Only predefined diagnostic codes may cross the command-line boundary."""


def private_directory(path):
    directory = Path(path)
    info = directory.lstat()
    if (not directory.is_absolute() or directory.resolve() != directory
            or not stat.S_ISDIR(info.st_mode) or info.st_uid != os.geteuid()
            or stat.S_IMODE(info.st_mode) != 0o700):
        raise ReleaseError("private_directory_required")


def validate_environment(env):
    keys = {"JWT_SECRET", "JWT_ALGORITHM", "ACCESS_TOKEN_EXPIRE_MINUTES",
            "REFRESH_TOKEN_EXPIRE_DAYS", "DATABASE_URL"}
    if any(key.upper() in keys and key != key.upper() for key in env):
        raise ReleaseError("ambiguous_settings")
    secret = env.get("JWT_SECRET", "")
    if (len(secret) < 32 or not secret.isascii() or not secret.isprintable()
            or secret.strip() != secret or len(set(secret)) < 12
            or env.get("JWT_ALGORITHM", "HS256") != "HS256"):
        raise ReleaseError("invalid_signing_settings")
    for name in ("ACCESS_TOKEN_EXPIRE_MINUTES", "REFRESH_TOKEN_EXPIRE_DAYS"):
        value = env.get(name, "1")
        if not value.isascii() or not value.isdecimal() or len(value) > 5 or int(value) <= 0:
            raise ReleaseError("invalid_token_lifetime")
    try:
        url = make_url(env["DATABASE_URL"])
        if (url.drivername != "postgresql+asyncpg" or not url.database or not url.username
                or any(not isinstance(v, str) for v in url.query.values())):
            raise ValueError
        if url.host in ("127.0.0.1", "localhost"):
            if url.query or not url.password:
                raise ValueError
            port = url.port
        else:
            if url.host or url.port is not None or not set(url.query) <= {"host", "port"}:
                raise ValueError
            private_directory(url.query["host"])
            port = int(url.query.get("port", "5432"))
        if port is not None and not 1 <= port <= 65535:
            raise ValueError
    except Exception:
        raise ReleaseError("invalid_local_database") from None
    return url


def migration_head():
    directory = Path(__file__).resolve().parents[1] / "alembic"
    heads = ScriptDirectory(str(directory)).get_heads()
    if len(heads) != 1:
        raise ReleaseError("migration_head")
    return heads[0]


_ROLE = text("""
    SELECT current_user = session_user AND current_user = :login
       AND current_database() = :database
       AND NOT pg_is_in_recovery()
       AND current_setting('default_transaction_read_only') = 'off'
       AND NOT has_schema_privilege(current_user, 'public', 'CREATE')
       AND NOT EXISTS (
         SELECT FROM pg_catalog.pg_roles r
         WHERE pg_has_role(session_user, r.oid, 'MEMBER')
           AND (r.rolsuper OR r.rolcreatedb OR r.rolcreaterole OR r.rolreplication OR r.rolbypassrls
                OR r.oid = (SELECT datdba FROM pg_catalog.pg_database WHERE datname=current_database())
                OR r.rolname IN ('pg_read_all_data','pg_write_all_data','pg_read_server_files',
                                 'pg_write_server_files','pg_execute_server_program')))
""")


async def diagnose(engine, head):
    """Read-only check against the same application pool used to serve the request."""
    stage = "database_unavailable"
    try:
        async with asyncio.timeout(5):
            async with engine.connect() as conn:
                await conn.execute(text("SET TRANSACTION READ ONLY"))
                stage = "unsafe_database_role_or_target"
                if not await conn.scalar(_ROLE, {"login": engine.url.username, "database": engine.url.database}):
                    return stage
                stage = "migration_unverified"
                versions = (await conn.scalars(text("SELECT version_num FROM public.alembic_version LIMIT 2"))).all()
                if versions != [head]:
                    return stage
    except Exception:
        return stage
    return None


def _json(body, status=200):
    headers = {"Cache-Control": "no-store"}
    if status == 401:
        headers["WWW-Authenticate"] = "Bearer"
    return JSONResponse(body, status_code=status, headers=headers)


def _error(status):
    detail = {
        401: "Увійдіть у систему ще раз.", 403: "Недостатньо прав.", 404: "Запис не знайдено.",
        409: "Звірте стан документа та повторіть операцію.", 422: "Перевірте введені дані.",
    }.get(status, "Не вдалося виконати запит.")
    return _json({"detail": detail}, status)


class Pilot:
    """Keep the original ASGI app intact. Do not send raw exception or validation input to clients."""

    def __init__(self, app, engine, head):
        self.app, self.engine, self.head = app, engine, head

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return await self.app(scope, receive, send)
        hosts = [v.lower().split(b":", 1)[0] for k, v in scope["headers"] if k.lower() == b"host"]
        if hosts not in ([b"127.0.0.1"], [b"localhost"]):
            return await _error(400)(scope, receive, send)
        path = scope["path"]
        if path == "/ready":
            if scope["method"] != "GET":
                return await _error(405)(scope, receive, send)
            if await diagnose(self.engine, self.head):
                return await _json({"status": "unavailable"}, 503)(scope, receive, send)
            return await _json({"status": "ready"})(scope, receive, send)
        if path.rstrip("/") in ("/openapi.json", "/redoc", "/docs", "/docs/oauth2-redirect",
                               "/api/v1/auth/register"):
            return await _error(404)(scope, receive, send)

        started = replaced = False

        async def safe_send(message):
            nonlocal started, replaced
            if replaced:
                return
            if message["type"] == "http.response.start":
                started = True
                if message["status"] >= 400:
                    replaced = True
                    return await _error(message["status"])(scope, receive, send)
                headers = [(k, v) for k, v in message["headers"] if k.lower() != b"cache-control"]
                message = dict(message, headers=headers + [(b"cache-control", b"no-store")])
            await send(message)

        try:
            await self.app(scope, receive, safe_send)
        except Exception:
            if not started:
                return await _error(500)(scope, receive, send)
            if not replaced:
                # A partially delivered download must not be completed as a successful response.
                raise RuntimeError("response interrupted") from None

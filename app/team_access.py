"""Rate limits for Office and a strict boundary for the hosted ERP."""
import asyncio
from collections import OrderedDict, deque
from ipaddress import ip_address
import os
import re
import time

from fastapi import HTTPException
from starlette.responses import JSONResponse, RedirectResponse

_DOMAIN = re.compile(r"(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,63}")
_AUTH = {"/api/v1/auth/login", "/api/v1/auth/token", "/api/v1/team/activate", "/api/v1/cloud/setup"}


def office():
    return os.environ.get("ERP_DESKTOP_SPACE") == "office"


def valid_host(host):
    return isinstance(host, str) and len(host) <= 253 and bool(_DOMAIN.fullmatch(host))


def _header(scope, name):
    values = [v for k, v in scope["headers"] if k.lower() == name]
    if len(values) != 1:
        return None
    try:
        return values[0].decode("ascii")
    except UnicodeError:
        return None


def public(path, method):
    return ((method == "GET" and (path in ("/", "/app", "/api/v1/cloud/state")
                                  or path.startswith("/app/assets/")))
            or (method == "POST" and path in _AUTH and path != "/api/v1/auth/token"))


def reject(status):
    return JSONResponse({"detail": "Доступ обмежено."}, status,
                        headers={"Cache-Control": "no-store", **({"Retry-After": "60"} if status == 429 else {})})


class OfficeBoundary:
    """Mac uses the default loopback policy. Hosted traffic requires the configured HTTPS host."""

    def __init__(self, app, host=None):
        if host is not None and not valid_host(host):
            raise ValueError("Invalid private host")
        self.app, self.host = app, host
        self.failures = OrderedDict()
        self.pending = asyncio.Semaphore(2)

    def peer(self, scope):
        if _header(scope, b"host") not in (self.host, self.host + ":443"):
            return None
        if _header(scope, b"x-forwarded-proto") != "https":
            return None
        if any(k.lower() == b"x-forwarded-host" for k, _ in scope["headers"]):
            if _header(scope, b"x-forwarded-host") not in (self.host, self.host + ":443"):
                return None
        if scope["method"] not in ("GET", "HEAD") or any(k.lower() == b"origin" for k, _ in scope["headers"]):
            if _header(scope, b"origin") != "https://" + self.host:
                return None
        try:
            return str(ip_address(_header(scope, b"x-real-ip") or scope["client"][0]))
        except (ValueError, KeyError, TypeError):
            return None

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return await self.app(scope, receive, send)
        path, method = scope["path"], scope["method"]
        identity = None
        if self.host:
            identity = self.peer(scope)
            if path == "/ready" and method == "GET" and _header(scope, b"host") == "healthcheck.railway.app":
                identity = "health"
            if identity is None:
                return await reject(403)(scope, receive, send)
            if path != "/ready" and not public(path, method):
                if path.rstrip("/").endswith("/panel") or not (path.startswith("/api/v1/companies/") or
                        (method == "GET" and path in ("/api/v1/desk/access", "/api/v1/auth/me"))):
                    return await reject(404)(scope, receive, send)
                if not (_header(scope, b"authorization") or "").startswith("Bearer "):
                    return await reject(401)(scope, receive, send)
            if path.startswith("/api/v1/") and method in ("POST", "PUT", "PATCH"):
                length = _header(scope, b"content-length") or ""
                if not length.isdecimal() or len(length) > 8 or int(length) > 10485760:
                    return await reject(413)(scope, receive, send)
            if path == "/":
                return await RedirectResponse("/app", status_code=303)(scope, receive, send)
            # Preserve Pilot checks. Never trust host, identity or forwarding
            # metadata past this boundary. Do not follow absolute redirects.
            headers = [(k, v) for k, v in scope["headers"] if not k.lower().startswith(
                (b"host", b"forwarded", b"x-forwarded-"))]
            scope = dict(scope, headers=headers + [(b"host", b"127.0.0.1")])
        elif any(k.lower().startswith((b"x-forwarded-", b"forwarded"))
                 for k, _ in scope["headers"]):
            return await reject(403)(scope, receive, send)
        if method != "GET" and re.match(r"^/api/v1/companies/[^/]+/users(?:/|$)", path):
            return await reject(403)(scope, receive, send)

        attempts = None
        if method == "POST" and path.rstrip("/") in _AUTH:
            size = _header(scope, b"content-length") or ""
            if not size.isdecimal() or len(size) > 5 or int(size) > 8192:
                return await reject(413)(scope, receive, send)
            # Reserve a slot before any expensive hash or concurrent request.
            key = identity, path.rstrip("/") if path.rstrip("/") != "/api/v1/auth/token" else "/api/v1/auth/login"
            attempts = self.failures.setdefault(key, deque())
            self.failures.move_to_end(key)
            if len(self.failures) > 1024:
                self.failures.popitem(last=False)
            now = time.monotonic()
            while attempts and attempts[0] <= now - 60:
                attempts.popleft()
            if len(attempts) >= 12:
                return await reject(429)(scope, receive, send)
            attempts.append(now)

        async def response(msg):
            if msg["type"] == "http.response.start":
                if attempts is not None and 200 <= msg["status"] < 300 and now in attempts:
                    attempts.remove(now)
                if self.host:
                    headers = [(k, v) for k, v in msg["headers"] if k.lower() != b"location" or
                               (v.startswith(b"/") and not v.startswith(b"//"))]
                    msg = dict(msg, headers=headers + [(b"strict-transport-security", b"max-age=86400")])
            await send(msg)

        if attempts is None:
            return await self.app(scope, receive, response)
        # Bound concurrent Argon2 work even across many staff identities.
        if self.pending.locked():
            return await reject(429)(scope, receive, send)
        async with self.pending:
            await self.app(scope, receive, response)

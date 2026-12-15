"""Hosted configuration, time codes and public URL policy without a live provider."""
import asyncio
import secrets

import httpx
import pytest
from starlette.responses import JSONResponse

from app.cloud_auth import match, totp
from app.team_access import OfficeBoundary
from scripts.cloud_server import configuration


def test_standard_authenticator():
    # RFC 6238, Appendix B SHA-1 test values truncated to six digits.
    secret = b"12345678901234567890"
    for stamp, code in ((59, "287082"), (1111111109, "081804"), (2000000000, "279037")):
        step = stamp // 30
        assert totp(secret, step) == code
        assert match(secret, code, step+1) == step
        assert match(secret, code, step+2) is None
        assert match(secret, "00000", step) is None


@pytest.mark.parametrize("value", ["", "http://localhost", "localhost", "example.com/path",
                                   "healthcheck.railway.app", "*.example.com", "127.0.0.1"])
def test_no_arbitrary_hosts(value, monkeypatch):
    monkeypatch.setattr("os.path.ismount", lambda _: True)
    with pytest.raises(RuntimeError):
        configuration(dict(RAILWAY_VOLUME_MOUNT_PATH="/data", RAILWAY_PUBLIC_DOMAIN=value,
                           PORT="8080", ERP_OTP_KEY=secrets.token_hex(32)), False)


def test_secrets_and_storage(monkeypatch):
    env = dict(RAILWAY_PUBLIC_DOMAIN="erp.up.railway.app", ERP_SETUP_KEY=secrets.token_urlsafe(34),
               ERP_OTP_KEY=secrets.token_hex(32), RAILWAY_VOLUME_MOUNT_PATH="/data", PORT="8080")
    monkeypatch.setattr("os.path.ismount", lambda _: False)
    with pytest.raises(RuntimeError):
        configuration(env, False)
    monkeypatch.setattr("os.path.ismount", lambda _: True)
    assert configuration(env, False)[-1] == 8080
    for changes in (dict(ERP_OTP_KEY="f"*64), dict(ERP_SETUP_KEY="short"),
                    dict(ERP_SETUP_KEY=env["ERP_OTP_KEY"]), dict(RAILWAY_VOLUME_MOUNT_PATH="")):
        with pytest.raises(RuntimeError):
            configuration({**env, **changes}, False)


def test_rate_and_host():
    async def simulate():
        async def service(scope, receive, send):
            return await JSONResponse({}, 401)(scope, receive, send)
        host = "sample.up.railway.app"
        app = OfficeBoundary(service, host)
        async with httpx.AsyncClient(base_url="https://"+host, transport=httpx.ASGITransport(app=app),
                                     headers={"X-Forwarded-Proto":"https","Origin":"https://"+host}) as c:
            url = "/api/v1/auth/login"
            assert (await c.post(url, json={}, headers={"Origin":"https://different.example"})).status_code == 403
            assert (await c.post(url, json={"data":"x"*8192})).status_code == 413
            for _ in range(12):
                assert (await c.post(url, json={})).status_code == 401
            assert (await c.post(url, json={})).status_code == 429
            assert (await c.post(url, json={}, headers={"X-Real-IP":"203.0.113.2"})).status_code == 401
            assert (await c.get("/api/v1/desk/access")).status_code == 401
            assert (await c.get("/openapi.json")).status_code == 404
    asyncio.run(simulate())

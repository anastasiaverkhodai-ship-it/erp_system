"""First-run broker. Use no external service and no real installation."""
import asyncio
import json
import secrets
from unittest.mock import Mock, AsyncMock

import httpx
import pytest

from scripts import first_run as first


def payload():
    pw = secrets.token_urlsafe(27)
    return dict(company=dict(edrpou="00123456", name="Навчальний приклад", salary_payment_day=6),
                owner=dict(first_name="Тест", last_name="Приклад", email="test@example.com"),
                password=pw, confirmation=pw)


@pytest.fixture()
def wizard(monkeypatch):
    monkeypatch.setenv("DATABASE_URL", first.OFFLINE)
    monkeypatch.setenv("ERP_RELEASE_PROFILE", "pilot")
    monkeypatch.setenv("JWT_SECRET", secrets.token_urlsafe(48))
    office = Mock()
    office.configured.return_value = False
    office.launch.return_value = "http://127.0.0.1:48901/app"
    office.db.database = "erp_workspace"
    office.db.url.return_value = "installer"
    demo = Mock()
    demo.launch.return_value = "http://127.0.0.1:48902/app"
    monkeypatch.setattr(first, "provision", AsyncMock())
    instance = first.Wizard(office, demo, 43770)
    instance.ticket()
    return instance


def request(app, path="/setup", method="POST", changes=None, data=None, raw=None):
    headers = {"X-ERP-Setup": app.token, "Origin": app.origin, "Content-Type": "application/json"}
    for key, value in (changes or {}).items():
        if value is None:
            del headers[key]
        else:
            headers[key] = value

    async def exchange():
        async with httpx.AsyncClient(base_url=app.origin, transport=httpx.ASGITransport(app=app)) as client:
            return await client.request(method, path, headers=headers,
                                        content=json.dumps(data).encode() if raw is None else raw)
    return asyncio.run(exchange())


@pytest.mark.parametrize("changes", [
    {"X-ERP-Setup": None}, {"Origin": None}, {"Origin": "null"}, {"Origin": "https://example.com"},
    {"Host": "localhost:43770"}, {"Content-Type": "text/plain"}, {"X-ERP-Setup": "wrong"},
])
def test_untrusted_submission(wizard, changes):
    assert request(wizard, changes=changes, data=payload()).status_code == 403
    assert not wizard.office.mock_calls and not wizard.demo.mock_calls


@pytest.mark.parametrize("case", ["rotated", "expired", "query", "public", "missing"])
def test_no_ticket_reuse_or_online_registration(wizard, case):
    old = wizard.token
    path = "/setup"
    if case == "rotated":
        wizard.ticket()
    if case == "expired":
        wizard.until = 0
    if case == "query":
        path += "?token=" + old
    if case == "public":
        path = "/api/v1/auth/register"
    if case == "missing":
        old = None
    response = request(wizard, path, changes={"X-ERP-Setup":old}, data=payload())
    assert response.status_code == 403 and not wizard.office.mock_calls


@pytest.mark.parametrize("case", ["admin", "db", "company_id", "login", "edrpou", "blank", "day",
                                  "vat", "short", "mismatch", "long", "method", "control"])
def test_reject_invalid_profile_before_starting_cluster(wizard, case):
    p = payload()
    change = {
        "admin": ("owner", "role", "admin"), "db": (None, "database", "other"),
        "company_id": ("company", "id", 1), "login": ("owner", "email", "x"),
        "edrpou": ("company", "edrpou", "123"), "blank": ("company", "name", "  "),
        "day": ("company", "salary_payment_day", 8), "vat": ("company", "vat_number", "bad"),
        "short": (None, "password", "short"), "mismatch": (None, "confirmation", "different"),
        "long": (None, "password", "x" * 257), "method": ("company", "inventory_valuation_method", "fifo"),
        "control": ("owner", "first_name", "name\n"),
    }
    section, field, value = change[case]
    (p[section] if section else p)[field] = value
    if field == "password":
        p["confirmation"] = value
    response = request(wizard, data=p)
    assert response.status_code == 422 and p["password"] not in response.text
    wizard.office.prepare.assert_not_called()
    first.provision.assert_not_awaited()


@pytest.mark.parametrize(("raw","status"), [(b"{",400),(b'{"x":1,"x":2}',400),(b"x" * 8193,413)])
def test_bad_request(wizard, raw, status):
    assert request(wizard, raw=raw).status_code == status and not wizard.office.mock_calls


def test_private_status_and_public_files(wizard):
    for path in first.PAGES:
        r = request(wizard, path, "GET", {"X-ERP-Setup":None})
        assert r.status_code == 200 and r.headers["cache-control"] == "no-store"
        assert "frame-ancestors 'none'" in r.headers["content-security-policy"]
        assert wizard.token not in r.text and "demo@example.com" not in r.text
    assert request(wizard, "/status", "GET", {"X-ERP-Setup": None}).status_code == 403
    assert request(wizard, "/status", "GET").json() == dict(configured=False, demo=True)
    assert request(wizard, "/open", data={}).status_code == 409
    assert request(wizard, "/.env", "GET").status_code == 403
    assert request(wizard, "/setup", "OPTIONS").status_code == 403


def test_registration_scope_and_no_replacement(wizard):
    p = payload()
    p["company"]["vat_number"] = "001234560001"
    assert request(wizard, data=p).json() == {"url": wizard.office.launch.return_value}
    wizard.office.db.url.assert_called_once_with(owner=True)
    profile, password, url, db = first.provision.await_args.args
    assert not profile.warehouses and not profile.products and not profile.counterparties
    assert profile.company.vat_number == p["company"]["vat_number"]
    assert password == p["password"] and url == "installer" and db == "erp_workspace"
    wizard.office.configured.return_value = True
    assert request(wizard, data=payload()).status_code == 409
    assert request(wizard, "/open", data={}).json() == {"url": wizard.office.launch.return_value}
    first.provision.assert_awaited_once()
    assert not wizard.demo.mock_calls


def test_demo_is_separate(wizard):
    assert request(wizard, "/demo", data={"company":{}}).status_code == 400
    assert request(wizard, "/demo", data={}).json() == {"url": wizard.demo.launch.return_value}
    wizard.demo = None
    assert request(wizard, "/demo", data={}).status_code == 404
    assert not wizard.office.mock_calls
    first.provision.assert_not_awaited()


def test_runtime_unavailable_after_setup_preserves_credentials(wizard):
    p = payload()
    wizard.office.launch.side_effect = ValueError(p["password"])
    result = request(wizard, data=p)
    assert result.status_code == 503 and p["password"] not in result.text
    wizard.office.configured.return_value = True
    assert request(wizard, "/status", "GET").json()["configured"]
    assert request(wizard, data=payload()).status_code == 409
    first.provision.assert_awaited_once()


def test_failure_stops_only_own_workspace(tmp_path):
    db = Mock()
    db.prepare.side_effect = RuntimeError
    space = first.Workspace(db, "office", tmp_path)
    with pytest.raises(RuntimeError):
        space.prepare()
    db.stop.assert_called_once()
    assert not space.started

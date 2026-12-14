"""Public HTML contains no company data. Data and writes use authenticated routes."""
from html.parser import HTMLParser
import re

from httpx import ASGITransport, AsyncClient
import pytest

from app.main import app


class SetupHTML(HTMLParser):
    def __init__(self):
        super().__init__()
        self.ids = {}
        self.nonces = []

    def handle_starttag(self, tag, attrs):
        info = dict(attrs)
        if "id" in info:
            assert info["id"] not in self.ids
            self.ids[info["id"]] = info
        assert not any(key.startswith("on") for key in info)
        if tag in ("script", "style"):
            self.nonces.append(info["nonce"])
        assert "src" not in info and "action" not in info


@pytest.mark.asyncio
async def test_setup_shell_needs_login_and_confines_data_to_this_tab():
    async with AsyncClient(transport=ASGITransport(app=app), base_url="https://test") as api:
        nonces = set()
        for _ in range(2):
            response = await api.get("/api/v1/payroll-setup/panel")
            assert response.status_code == 200 and response.headers["cache-control"] == "no-store"
            assert response.headers["referrer-policy"] == "no-referrer"
            page = SetupHTML()
            page.feed(response.text)
            first, second = page.nonces
            assert first == second and len(first) >= 30 and first not in nonces
            nonces.add(first)
            policy = response.headers["content-security-policy"]
            for flag in ("default-src 'none'", "form-action 'none'", "connect-src 'self'",
                         "frame-ancestors 'none'", "base-uri 'none'", f"script-src 'nonce-{first}'"):
                assert flag in policy
            assert "hidden" in page.ids["workspace"]
            assert "hidden" not in page.ids["login"]
            for unsafe in ("__NONCE__", "__SCRIPT__", "localStorage", "sessionStorage", "innerHTML",
                           "document.cookie", "sendBeacon", "unsafe-inline", "/generate"):
                assert unsafe not in response.text
            assert set(re.findall(r'\$\("([A-Za-z]+)"\)', response.text)) <= page.ids.keys()
            assert {"companyForm", "employeeForm", "recordForm", "contract", "rate", "hire",
                    "psp", "insurance", "reports", "logout"} <= page.ids.keys()


@pytest.mark.asyncio
async def test_no_anonymous_directory_or_records_and_no_new_write_api():
    async with AsyncClient(transport=ASGITransport(app=app), base_url="https://test") as api:
        for path in ("access", "companies/1/employees/2/records"):
            url = "/api/v1/payroll-setup/" + path
            assert (await api.get(url)).status_code == 401
            assert (await api.post(url, json={})).status_code == 405

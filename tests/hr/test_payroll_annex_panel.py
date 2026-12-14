"""Confidential panel shell. No access to any database."""
from html.parser import HTMLParser
import re

from httpx import ASGITransport, AsyncClient
import pytest

from app.main import app


class Panel(HTMLParser):
    def __init__(self):
        super().__init__()
        self.ids = {}
        self.nonces = []

    def handle_starttag(self, tag, attrs):
        info = dict(attrs)
        assert not any(key.startswith("on") for key in info)
        if "id" in info:
            assert info["id"] not in self.ids
            self.ids[info["id"]] = info
        if tag in ("script", "style"):
            self.nonces.append(info["nonce"])
        assert "src" not in info and "action" not in info


@pytest.mark.asyncio
async def test_public_shell_has_no_data_and_requires_fresh_login():
    base = "/api/v1/companies/7/payroll-annexes"
    async with AsyncClient(transport=ASGITransport(app=app), base_url="https://test") as api:
        nonces = set()
        for _ in range(2):
            reply = await api.get(base + "/panel")
            assert reply.status_code == 200 and reply.headers["cache-control"] == "no-store"
            assert reply.headers["x-erp-filing-status"] == "BLOCKED"
            assert reply.headers["referrer-policy"] == "no-referrer"
            csp = reply.headers["content-security-policy"]
            for directive in ("default-src 'none'", "form-action 'none'", "base-uri 'none'",
                              "frame-ancestors 'none'", "connect-src 'self'"):
                assert directive in csp
            doc = Panel()
            doc.feed(reply.text)
            first, second = doc.nonces
            assert first == second and len(first) >= 30 and first not in nonces
            nonces.add(first)
            for tag in ("script", "style"):
                assert f"{tag}-src 'nonce-{first}'" in csp
            for forbidden in ("__NONCE__", "__SCRIPT__", "innerHTML", "localStorage", "sessionStorage",
                              "document.cookie", "sendBeacon", "unsafe-inline", "/generate"):
                assert forbidden not in reply.text
            assert "disabled" in doc.ids["signin"] and "hidden" in doc.ids["workspace"]
            assert "Офіційне формування заблоковано" in reply.text
            assert set(re.findall(r'el\\("([a-zA-Z]+)"\\)', reply.text)) <= doc.ids.keys()
            assert {"source", "target", "create", "capture", "requirements", "header", "preview",
                    "packet", "xml", "save", "replay", "logout", "trusted", "comparison", "sha"} <= doc.ids.keys()
        assert (await api.get(base + "/drafts?kind=d1&month=2026-09")).status_code == 401


@pytest.mark.asyncio
async def test_month_panel_links_scope_and_separate_selection():
    async with AsyncClient(transport=ASGITransport(app=app), base_url="https://test") as api:
        page = await api.get("/api/v1/companies/7/payroll-annexes/panel")
        denied = await api.post("/api/v1/companies/7/payroll-annexes/month-review", json={"month": "2026-09"})
    assert denied.status_code == 401
    panel = Panel()
    panel.feed(page.text)
    assert 'href="/api/v1/payroll-setup/panel"' in page.text and 'href="#monthReview"' in page.text
    assert panel.ids["monthForm"]["autocomplete"] == "off"
    assert panel.ids["reviewMonth"]["type"] == "month"
    assert panel.ids["reviewSet"]["type"] == "submit"
    assert panel.ids["setResult"]["role"] == "status" and "hidden" in panel.ids["setResult"]
    assert {"setForms", "revisionChoices", "reviewCorrection", "grossStatus", "setProof"} <= panel.ids.keys()
    assert "/payroll-annexes/month-review" in page.text


@pytest.mark.asyncio
async def test_header_check_has_its_own_scope_and_explicit_file_submission():
    async with AsyncClient(transport=ASGITransport(app=app), base_url="https://test") as api:
        page = await api.get("/api/v1/companies/7/payroll-annexes/panel")
    assert page.status_code == 200
    panel = Panel()
    panel.feed(page.text)
    fields = panel.ids
    assert fields["headerFiles"]["autocomplete"] == "off"
    assert fields["checkReport"]["inputmode"] == "numeric"
    assert fields["checkTrusted"]["maxlength"] == "64"
    for key in ("checkExtract", "checkDocuments", "checkTrusted", "checkReport"):
        assert "required" in fields[key] and "name" not in fields[key]
    assert fields["checkExtract"]["type"] == fields["checkDocuments"]["type"] == "file"
    assert "application/json" in fields["checkExtract"]["accept"]
    assert "multiple" not in fields["checkExtract"] and "multiple" in fields["checkDocuments"]
    assert fields["checkHeaders"]["type"] == fields["clearHeaders"]["type"] == "button"
    assert "hidden" in fields["headerResult"] and fields["headerResult"]["role"] == "status"
    assert "headerProof" in fields and "headerMatch" in fields and "4ДФ" in page.text
    assert page.text.count("/annex-archive/header-check") == 1
    for forbidden in ("file.name", "extractFile.name", "webkitRelativePath", "new FormData", "readAsDataURL"):
        assert forbidden not in page.text


@pytest.mark.asyncio
@pytest.mark.parametrize("company", ["0", "-1", "unknown", "2147483648"])
async def test_shell_rejects_invalid_company(company):
    async with AsyncClient(transport=ASGITransport(app=app), base_url="https://test") as api:
        assert (await api.get(f"/api/v1/companies/{company}/payroll-annexes/panel")).status_code == 422

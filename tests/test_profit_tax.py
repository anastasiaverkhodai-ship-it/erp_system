"""Input boundary and public shell. Never access a database here."""
import re

from fastapi.testclient import TestClient
import pytest
from pydantic import ValidationError

from app.main import app
from app.schemas.profit_tax import Calculate, ProfileCreate, SaveDraft
from app.services.profit_tax_service import fingerprint


PROFILE = dict(tax_year=2026, regime="standard_resident", prior_income="2000000.00",
               source="Звіт за 2025", request_key="synthetic-key-1")
FACTS = dict(profile_id=1, period_end="2026-12-31", differences_mode="all",
             adjustments=[], differences_checked=True)
ROW = dict(kind="increase", amount=10, source="Акт 1", line="рядок 1")


@pytest.mark.parametrize("value", [True, -1, 0.1, "1e3", "NaN", "1.001", "-0", "10000000000000000",
                                    " 9", "2,05", "", "3\n", None])
def test_no_lossy_money(value):
    with pytest.raises(ValidationError):
        ProfileCreate(**dict(PROFILE, prior_income=value))


@pytest.mark.parametrize("patch", [dict(regime="unknown"), dict(tax_year=2025), dict(source="  "),
                                   dict(replaces_id=4), dict(reason="без заміни"), dict(source="акт\u200b02"),
                                   dict(request_key="x"), dict(actor_id=1), dict(company_id=1)])
def test_invalid_profile(patch):
    with pytest.raises(ValidationError):
        ProfileCreate(**dict(PROFILE, **patch))


@pytest.mark.parametrize("patch", [
    dict(period_end="2026-2-1"), dict(period_end="2026-02-29"), dict(profile_id=True),
    dict(differences_checked=False), dict(differences_checked=1), dict(differences_mode="waiver"),
    dict(waiver_source="Наказ"), dict(tax=0), dict(rate=0), dict(previous_tax=0), dict(income=100),
    dict(adjustments=[ROW, dict(ROW, kind="decrease", source="  АКТ   1 ", line=" РЯДОК  1 ")]),
    dict(adjustments=[dict(ROW, amount=0)]), dict(adjustments=[dict(ROW, amount=2.1)]),
    dict(adjustments=[dict(ROW, amount=True)]), dict(adjustments=[dict(ROW, amount=-2)]),
    dict(adjustments=[ROW], differences_mode="waiver", waiver_source="Наказ"),
])
def test_only_confirmed_sources_and_server_amounts(patch):
    with pytest.raises(ValidationError):
        Calculate(**dict(FACTS, **patch))


def test_normalized_period_replay_and_snapshot():
    facts = Calculate(**dict(FACTS, differences_mode="waiver", waiver_source="Наказ   1",
                              adjustments=[dict(ROW, kind="loss")]))
    assert facts.waiver_source == "Наказ 1"
    encoded = facts.model_dump(mode="json")
    assert Calculate.model_validate(encoded) == facts
    digest = fingerprint(encoded)
    assert digest == fingerprint(dict(reversed(list(encoded.items()))))
    assert digest != fingerprint(dict(encoded, adjustments=[]))
    with pytest.raises(ValidationError):
        SaveDraft(request_key="synthetic-save", calculation=facts, expected_digest=digest, replaces_id=1)


def test_panel_private_single_origin_no_official_endpoint():
    with TestClient(app) as client:
        path = "/api/v1/profit-tax/panel"
        first, second = client.get(path), client.get(path)
        assert first.status_code == second.status_code == 200
        nonce = re.search(r'<script nonce="([^"]+)">', first.text)[1]
        assert nonce not in second.text and "__SCRIPT__" not in first.text
        csp = first.headers["content-security-policy"]
        assert f"script-src 'nonce-{nonce}'" in csp and "connect-src 'self'" in csp
        assert "frame-ancestors 'none'" in csp and first.headers["cache-control"] == "no-store"
        assert not any(key in first.text for key in ("localStorage", "sessionStorage", ".innerHTML"))
        assert first.headers["x-erp-filing-status"] == "BLOCKED"
        assert client.post("/api/v1/companies/1/profit-tax/submit", json={}).status_code == 404

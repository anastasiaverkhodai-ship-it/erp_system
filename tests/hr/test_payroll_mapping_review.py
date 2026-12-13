"""Independent decision channels use the same explicit field inventory."""

from base64 import b64encode
from datetime import date
from hashlib import sha256
from pathlib import Path
import re
from types import SimpleNamespace

from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
import pytest
from pydantic import ValidationError

from app.api.v1.payroll_mapping_review import router
from app.schemas.payroll_mapping_review import MappingDecision, ReviewPolicyChange
from app.services import payroll_mapping_review_service as reviews


def sample(**edits):
    return dict(dict(
        method="oral", request_key="synthetic", expected_policy_id=7,
        manifest_sha256=reviews.MANIFEST, reviewed_commit=reviews.REVIEWED_COMMIT,
        reviewer_name="Synthetic Reviewer", reviewer_ref="user:89", role="accountant",
        competence_ref="test competency", authority_ref="test scope",
        independence_confirmed=True, personal_attestation=True,
        review_date="2025-03-01", income_months=["2025-01"],
        field_ids=["d1:header:HZ"], reason="Test case for the channel only",
        applicable_from="2025-01-01", decision="approve",
    ), **edits)


def test_written_bytes_bound_to_digest_and_not_retained():
    fixture = b"test-only"
    digest = sha256(fixture).hexdigest()
    inp = sample(method="written", signed_decision_sha256=digest,
                 signed_document_base64=b64encode(fixture).decode())
    claim = MappingDecision(**inp)
    assert claim.model_dump()["signed_decision_sha256"] == digest
    assert "signed_document_base64" not in claim.model_dump()
    assert inp["signed_document_base64"] not in repr(claim)
    for wrong in ("", "!!", b64encode(b"tamper").decode()):
        with pytest.raises(ValidationError):
            MappingDecision(**dict(inp, signed_document_base64=wrong))


@pytest.mark.parametrize("changes", [
    {"method": "oral", "signed_document_base64": "YQ=="},
    {"method": "written", "signed_decision_sha256": "1" * 64},
    {"method": "written", "signed_document_base64": "YQ=="},
    {"method": "automatic"}, {"decision": "pending"}, {"review_date": "2025-02-29"},
    {"review_date": "20250101"}, {"income_months": ["0000-01"]}, {"field_ids": ["OPS"]},
    {"review_date": 0}, {"applicable_through": "2024-12-31"},
    {"expected_policy_id": True}, {"reviewer_ref": "   "}, {"reason": "a\0b"},
    {"authority_ref": ""}, {"competence_ref": ""}, {"independence_confirmed": "true"},
    {"personal_attestation": 1}, {"role": ""}, {"mode": "oral_or_written"},
    {"income_months": ["2025-01", "2025-01"]}, {"field_ids": ["*"]},
])
def test_review_claims_cannot_supply_policy_or_imply_scope(changes):
    with pytest.raises(ValidationError):
        MappingDecision(**sample(**changes))


def test_policy_is_explicit_and_versioned():
    for body in ({"mode": "oral_or_written"}, {"mode": "oral", "expected_policy_id": None}):
        with pytest.raises(ValidationError):
            ReviewPolicyChange(request_key="x", reason="test", **body)


def test_approved_fields_do_not_include_unreviewed_or_outside_fields():
    fields = reviews.catalog(verify_sources=True)
    assert len(fields) == 205 and "MAPPING205" not in fields
    actor = SimpleNamespace(id=30, first_name="Test", last_name="Clerk", email="test@example.com")
    payload = reviews.decision_payload(MappingDecision(**sample()), actor, fields)
    assert payload["field_ids"] == ["d1:header:HZ"]
    assert payload["signed_decision_sha256"] is None
    assert "expected_policy_id" not in payload
    for changes in ({"reviewer_ref": "user:30"}, {"reviewer_ref": "TEST@example.com"},
                    {"reviewer_name": "CLERK    Test"}, {"field_ids": ["d1:header:UNKNOWN"]}):
        with pytest.raises(reviews.ReviewConflict):
            reviews.decision_payload(MappingDecision(**sample(**changes)), actor, fields)


def test_changed_packet_is_unavailable_even_if_the_file_looks_valid(tmp_path):
    folder = tmp_path / reviews.TARGET
    folder.mkdir(parents=True)
    manifest = folder / "review_manifest.json"
    manifest.write_bytes(b"{}")
    with pytest.raises(reviews.CandidateUnavailable):
        reviews.catalog(tmp_path)
    manifest.write_bytes((reviews.ROOT / reviews.TARGET / manifest.name).read_bytes())
    (folder / "field_review.csv").write_bytes(b"review_id,label\nd1:header:HZ,changed\n")
    with pytest.raises(reviews.CandidateUnavailable):
        reviews.catalog(tmp_path)


@pytest.mark.asyncio
async def test_coverage_before_pinned_form_date_does_not_read_decisions():
    result = await reviews.coverage(None, 71, "2020-06", date(2026, 7, 16))
    assert result["form_effective_from"] == date(2026, 7, 17)
    assert result["form_applicable"] is False
    assert result["counts"] == {"approve": 0, "reject": 0, "pending": 205}
    assert all(r["decision"] == "pending" and r["event_id"] is r["method"] is None
               for r in result["fields"])


@pytest.mark.parametrize("dates", [[], ["20260717"], ["2026-07-17", "2026-07-18"], [None]])
def test_packet_requires_one_canonical_form_date(monkeypatch, dates):
    rows = [{"review_id": str(i), "label": "test", "form_effective_from": day}
            for i, day in enumerate(dates)]
    monkeypatch.setattr(reviews.csv, "DictReader", lambda stream: iter(rows))
    with pytest.raises(reviews.CandidateUnavailable):
        reviews.catalog()


@pytest.mark.asyncio
async def test_public_shell_has_no_company_data_and_uses_a_fresh_nonce():
    app = FastAPI()
    app.include_router(router, prefix="/api/v1")
    url = "/api/v1/companies/73/payroll-mapping-review"
    async with AsyncClient(transport=ASGITransport(app=app), base_url="https://test") as client:
        one = await client.get(url + "/panel")
        two = await client.get(url + "/panel")
        assert one.status_code == two.status_code == 200
        assert one.headers["cache-control"] == "no-store"
        assert "frame-ancestors 'none'" in one.headers["content-security-policy"]
        assert one.headers["content-security-policy"] != two.headers["content-security-policy"]
        nonce, = set(re.findall('nonce="([^"]+)"', one.text))
        assert nonce != "__NONCE__" and "'nonce-" + nonce + "'" in one.headers["content-security-policy"]
        assert reviews.MANIFEST not in one.text
        assert "localStorage" not in one.text and "innerHTML" not in one.text
        assert (await client.get(url)).status_code == 401
        assert (await client.post(url + "/decisions", content=b"{}", headers={
            "Content-Length": "11485760"})).status_code == 413


def test_profile_scope_requires_explicit_grants_and_admin_rights():
    methods = set(reviews.METHODS.values())
    policy = reviews.SET_POLICY
    read = reviews.READ_DECISION
    admin = reviews.MANAGE_PROFILES
    user_admin = {"users.read", "users.update"}
    assert reviews.profile_rights(methods, product=True) == set()
    assert reviews.profile_rights(methods | {read}, product=True) == methods | {read}
    assert reviews.profile_rights(methods | {read, policy}, product=False) == set()
    assert reviews.profile_rights(user_admin | {policy}, product=True) == {admin, policy}
    assert reviews.profile_rights({"users.update", policy}, product=True) == {policy}
    assert reviews.profile_rights(user_admin | {policy}, product=False) == set()
    assert reviews.profile_rights(user_admin | {policy, "companies.update"}, product=False) == {admin, policy}
    assert reviews.profile_rights({admin, "employees.manage", "companies.update"}, product=True) == set()


@pytest.mark.parametrize("changes", [
    {"profiles": ["oral", "oral"]}, {"profiles": ["admin"]}, {"profiles": ["users.update"]},
    {"company_id": 1}, {"actor_id": 7}, {"expected_revision": "a" * 63},
    {"reason": "  "}, {"reason": "bad\0reason"},
])
def test_profile_change_is_not_a_generic_grant(changes):
    from app.schemas.payroll_mapping_review import ProfileSelection

    attrs = dict(profiles=["oral", "observer"], reason="Test configuration", expected_revision="a" * 64)
    with pytest.raises(ValidationError):
        ProfileSelection(**dict(attrs, **changes))


@pytest.mark.asyncio
async def test_product_and_company_paths_have_distinct_documentation_and_no_public_decisions():
    app = FastAPI()
    app.include_router(router, prefix="/api/v1")
    spec = app.openapi()["paths"]
    product = "/api/v1/phase13/payroll-mapping-review"
    company = "/api/v1/companies/{company_id}/payroll-mapping-review"
    assert spec[product]["get"]["operationId"] != spec[company]["get"]["operationId"]
    assert not any(p["name"] == "company_id" for p in spec[product]["get"]["parameters"])
    async with AsyncClient(transport=ASGITransport(app=app), base_url="https://test") as client:
        shell = await client.get(product + "/panel")
        assert shell.status_code == 200 and reviews.MANIFEST not in shell.text
        assert 'id="profileAdmin" hidden' in shell.text
        for tail in ("", "/coverage", "/profiles/1"):
            assert (await client.get(product + tail)).status_code == 401

"""Independent decision channels use the same explicit field inventory."""

from base64 import b64encode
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

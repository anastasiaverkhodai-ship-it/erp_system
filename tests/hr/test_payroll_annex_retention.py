"""Offline tamper, typed source and confidential transport checks."""
from datetime import date
from decimal import Decimal
from hashlib import sha256
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

from httpx import ASGITransport, AsyncClient
from pydantic import ValidationError
import pytest

from app.main import app
from app.schemas.payroll_annex_archive import AnnexSources, Evidence, SaveArchive
from app.services.payroll_annex_retention import (
    inspect_archive, request_digest, require_empty_draft,
)
from app.services.payroll_regulatory_draft_archive import create_draft_archive
from app.services.payroll_regulatory_form_fields import FormFieldError
from test_payroll_regulatory_draft_archive import example


@pytest.mark.asyncio
async def test_stored_package_rejects_resealed_or_foreign_metadata():
    db, _, args = example()
    archive = await create_draft_archive(db, **args)
    expected = json.loads(archive.content)
    row = SimpleNamespace(company_id=8, report_id=3, content=archive.content,
                          archive_sha256=archive.archive_sha256,
                          xml_sha256=expected["preview"]["document_sha256"])
    packet, document = inspect_archive(row)
    assert packet == expected and sha256(document).hexdigest() == row.xml_sha256
    for changes in (dict(company_id=10), dict(report_id=9), dict(content=archive.content + b" "),
                    dict(xml_sha256="b" * 64), dict(archive_sha256="c" * 64)):
        with pytest.raises(FormFieldError):
            inspect_archive(SimpleNamespace(**{**vars(row), **changes}))
    for change in (dict(official_generation="APPROVED"), dict(status="ACCEPTED"), dict(row_count=True),
                   dict(regulator_accepted=True), dict(statutory_mapping_approved=0), dict(structure_valid=1),
                   dict(field_contract_sha256="a" * 64), dict(draft_scope={}), dict(unresolved_dependencies=[]),
                   dict(unresolved_dependencies=["INDEPENDENT_DECLARATION_AND_ROW_SOURCE_REVIEW"])):
        changed = dict(expected, preview=dict(expected["preview"], **change))
        content = json.dumps(changed, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()
        with pytest.raises(FormFieldError):
            inspect_archive(SimpleNamespace(**dict(vars(row), content=content,
                                                    archive_sha256=sha256(content).hexdigest())))


@pytest.mark.parametrize("value", [b"issuer", date(2026, 9, 1), Decimal("15.00"), 1, True, None])
def test_request_keeps_type_and_source_bytes_distinct(value):
    first = request_digest({"a": value, "b": [0]})
    assert first == request_digest({"b": [0], "a": value})
    assert first != request_digest({"a": str(value), "b": [0]})
    if type(value) is bytes:
        assert first != request_digest({"a": ["bytes", sha256(value).hexdigest()], "b": [0]})


@pytest.mark.parametrize("value", [float("nan"), 10.1, Decimal("Infinity"), {1: "not a key"}])
def test_invalid_request_types_are_not_normalized(value):
    with pytest.raises(FormFieldError):
        request_digest({"rows": [value]})


def source():
    _, _, args = example()
    return {k: v for k, v in args.items() if k not in ("company_id", "report_id")}


@pytest.mark.parametrize("change", [
    {"kind": "4df"}, {"report_type": "correction"}, {"report_type": "new"}, {"receipt": None},
    {"actor_id": 1}, {"company_id": 8}, {"report_id": 3}, {"official_generation": "APPROVED"},
    {"rows": []}, {"rows": [{"usc": 2.50}]}, {"rows": [{"amount": True}]}, {"document_number": None},
    {"document_number": True}, {"tax_office_code": 2601}, {"declaration": {}},
])
def test_http_input_cannot_replace_scope_or_coerce_values(change):
    assert AnnexSources(**source()).inputs() == source()
    with pytest.raises(ValidationError):
        AnnexSources(**dict(source(), **change))


def test_save_requires_key_and_digest_and_hides_evidence_bytes():
    command = dict(sources=source(), request_key="opaque.01", expected_archive_sha256="a" * 64)
    assert SaveArchive(**command).sources.inputs() == source()
    for change in (dict(request_key="x"), dict(expected_archive_sha256="f" * 63), dict(actor_id=1)):
        with pytest.raises(ValidationError):
            SaveArchive(**dict(command, **change))
    proof = dict(reference="synthetic", sha256=sha256(b"a").hexdigest(), content_base64="YQ==")
    evidence = Evidence(**proof)
    assert evidence.decode() == dict(reference="synthetic", sha256=proof["sha256"], content=b"a")
    assert "content_base64" not in evidence.model_dump() and "YQ==" not in repr(evidence)
    for malformed in ("YQ=!", "YR==", "YQ==\n", "Yg==", "IA=="):
        with pytest.raises(ValueError):
            Evidence(**dict(proof, content_base64=malformed)).decode()


@pytest.mark.asyncio
async def test_populated_draft_fails_before_render():
    db = SimpleNamespace(scalar=AsyncMock(return_value=4))
    with pytest.raises(FormFieldError):
        await require_empty_draft(db, company_id=8, report_id=3)


@pytest.mark.asyncio
@pytest.mark.parametrize("body,headers,code", [
    (b'{"sources":{"x":1,"x":"confidential"}}', {}, 422),
    (b'{"x":"confidential"}', {"content-type": "text/plain"}, 415),
    (b'{"x":"confidential"}', {"content-length": "33554433"}, 413),
    (b'{"x":"confidential"}', {"content-length": "invalid"}, 411),
    (b'{"x":"confidential"}', {"content-length": "2"}, 422),
    (b'{"x":"confidential\xff"}', {}, 422),
])
async def test_untrusted_transport_rejected_before_authorization(body, headers, code):
    path = "/api/v1/companies/8/payroll-regulatory-reports/3/annex-archive/preview"
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as api:
        result = await api.post(path, content=body, headers={"content-type": "application/json", **headers})
        assert result.status_code == code and "confidential" not in result.text

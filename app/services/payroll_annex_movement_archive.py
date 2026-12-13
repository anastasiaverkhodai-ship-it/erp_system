"""Read-only, portable movement archive. Separate sources and trusted SHA-256 required."""
from base64 import b64encode
from hashlib import sha256
from hmac import compare_digest
import json
from typing import Literal

from pydantic import Field

from app.schemas.payroll_annex_archive import (
    AnnexSources, Deadline, Digest, Evidence, Previous, Receipt, Row, StrictInput,
)
from app.services.payroll_annex_correction_control import draft_movement_preview
from app.services.payroll_annex_retention import request_digest
from app.services.payroll_regulatory_form_fields import CONTRACT_SHA256, FormFieldError
from app.services.payroll_regulatory_xsd_contract import FORMS, HASHES


_SCHEMA = "payroll-internal-annex-movement-v1"
_REFERENCE = _SCHEMA + ".json"


class MovementSources(AnnexSources):
    report_type: Literal["new", "correction"]
    action: Literal["add", "remove"]
    original: Previous
    original_xml: Evidence
    receipt: Receipt
    deadline: Deadline
    rows: list[Row] = Field(max_length=10000, repr=False)

    def inputs(self):
        values = super().inputs()
        raw = self.original_xml.decode()
        if (not raw["reference"].strip() or raw["reference"] != raw["reference"].strip()
                or not compare_digest(raw["sha256"], self.receipt.document_sha256)):
            raise FormFieldError("Original archive reference mismatch")
        values["original_xml"] = raw["content"]
        return values


class MovementPreview(StrictInput):
    sources: MovementSources = Field(repr=False)


class MovementReplay(MovementPreview):
    archive: Evidence = Field(repr=False)
    trusted_sha256: Digest


def _package(sources, preview, company_id, report_id):
    """Use only the freshly rendered XML and controls. Keep source documents separate."""
    code = FORMS[sources.kind]
    xml = preview.get("xml")
    scope = preview.get("draft_scope")
    if (preview.get("official_generation") != "BLOCKED"
            or preview.get("statutory_mapping_approved") is not False
            or preview.get("regulator_accepted") is not False
            or preview.get("structure_valid") is not True
            or preview.get("status") != "INTERNAL_CANDIDATE_NOT_FOR_FILING"
            or preview.get("action") != sources.action or preview.get("report_type") != sources.report_type
            or preview.get("form_code") != code or type(scope) is not dict
            or scope.get("company_id") != company_id or scope.get("report_id") != report_id
            or scope.get("kind") != sources.kind or not preview.get("unresolved_dependencies")
            or type(xml) is not bytes or not xml or sha256(xml).hexdigest() != preview.get("document_sha256")
            or preview.get("source_proof", {}).get("original_sha256") != sources.original_xml.sha256):
        raise FormFieldError("Unverified internal movement controls")

    controls = {key: value for key, value in preview.items() if key != "xml"}
    comparison = request_digest([_SCHEMA, controls, sources.original_xml.model_dump()])
    packet = dict(schema=_SCHEMA, comparison_sha256=comparison, document_type=sources.report_type,
                  schema_sha256=HASHES[code], common_types_sha256=HASHES["common_types"],
                  field_contract_sha256=CONTRACT_SHA256, preview=controls,
                  xml_base64=b64encode(xml).decode("ascii"))
    content = json.dumps(packet, ensure_ascii=False, sort_keys=True,
                         separators=(",", ":"), allow_nan=False).encode("utf-8")
    # Replay must always fit the existing Evidence transport contract.
    if len(content) > 4_000_000:
        raise FormFieldError("Movement archive exceeds evidence limit")
    summary = dict(archive_sha256=sha256(content).hexdigest(), comparison_sha256=comparison,
                   xml_sha256=preview["document_sha256"], draft_scope=scope, action=sources.action,
                   row_count=preview["row_count"], document_type=sources.report_type,
                   official_generation="BLOCKED", statutory_mapping_approved=False, regulator_accepted=False,
                   issuer_authenticated=False, unresolved_dependencies=preview["unresolved_dependencies"])
    return summary, content


async def _render(db, company_id, report_id, data):
    preview = await draft_movement_preview(db, company_id=company_id, report_id=report_id,
                                           **data.sources.inputs())
    return _package(data.sources, preview, company_id, report_id)


async def preview_movement(db, *, company_id, report_id, data: MovementPreview):
    """Return one sensitive internal packet for the authorized reviewer to store securely."""
    summary, content = await _render(db, company_id, report_id, data)
    archive = dict(reference=_REFERENCE, sha256=summary["archive_sha256"],
                   content_base64=b64encode(content).decode("ascii"))
    return dict(summary, status="MOVEMENT_INTERNAL_PREVIEW", archive=archive)


async def reconcile_movement(db, *, company_id, report_id, data: MovementReplay):
    """Never parse or trust the submitted archive as input to the renderer."""
    if data.archive.reference != _REFERENCE or not compare_digest(data.trusted_sha256, data.archive.sha256):
        raise FormFieldError("Unverified external archive fingerprint")
    content = data.archive.decode()["content"]
    summary, expected = await _render(db, company_id, report_id, data)
    if not compare_digest(content, expected):
        raise FormFieldError("Movement archive differs from the independent rendering")
    return dict(summary, status="MOVEMENT_ARCHIVE_MATCH", matched=True)

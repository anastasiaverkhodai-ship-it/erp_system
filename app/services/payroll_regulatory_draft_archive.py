"""Reproducible, internal D1/D5/D6 XML evidence for the independent review.

Store the archive in private storage and its digest in a separate trusted
record. The XML contains personal data. This service does not store a file,
establish the identity of the issuer, or approve any statutory fields.
"""
from base64 import b64encode
from dataclasses import dataclass, field
from hashlib import sha256
from hmac import compare_digest
import json
import re

from app.services.payroll_annex_d1_amounts import check_detail_balances
from app.services.payroll_regulatory_draft_preview import draft_preview
from app.services.payroll_regulatory_draft_replacement import draft_replacement_preview
from app.services.payroll_regulatory_form_fields import CONTRACT_SHA256, FormFieldError
from app.services.payroll_regulatory_xsd_contract import FORMS, HASHES


@dataclass(frozen=True)
class DraftArchive:
    content: bytes = field(repr=False)
    archive_sha256: str


_ORIGINAL = {"company_id", "report_id", "kind", "declaration", "rows", "tax_office_code"}
_REPLACEMENT = {"original", "receipt", "deadline"}


async def create_draft_archive(db, **sources) -> DraftArchive:
    """Use the same trusted inputs as draft_preview or draft_replacement_preview.

    No caller-supplied XML, status, totals or precomputed preview is accepted.
    Original documents may omit report_type. Replacements must specify it.
    """
    kind = sources.get("kind")
    mode = sources.pop("report_type", "original")
    if (type(kind) is not str or kind not in ("d1", "d5", "d6")
            or type(mode) is not str or mode not in ("original", "new", "correction")):
        raise FormFieldError("Expected a D1, D5 or D6 internal draft")
    original = mode == "original"
    required = _ORIGINAL if original else _ORIGINAL | _REPLACEMENT
    allowed = required | ({"document_number"} if original else {"document_number", "succession"})
    if not required <= sources.keys() <= allowed:
        raise FormFieldError("Complete and exact draft sources required")

    if original:
        preview = await draft_preview(db, **sources)
    else:
        preview = await draft_replacement_preview(db, report_type=mode, **sources)
        if kind == "d1" and mode == "correction":
            check_detail_balances(sources["original"]["rows"], sources["rows"])

    code = FORMS[kind]
    status = "INTERNAL_PREVIEW_NOT_FOR_FILING" if original else "INTERNAL_CANDIDATE_NOT_FOR_FILING"
    scope = preview.get("draft_scope")
    xml = preview.get("xml")
    if (preview.get("official_generation") != "BLOCKED"
            or preview.get("statutory_mapping_approved") is not False
            or preview.get("regulator_accepted") is not False
            or preview.get("structure_valid") is not True
            or preview.get("status") != status or preview.get("form_code") != code
            or preview.get("report_type", "original") != mode
            or type(scope) is not dict
            or any(scope.get(k) != sources[k] for k in ("company_id", "report_id", "kind"))
            or type(xml) is not bytes or not xml
            or sha256(xml).hexdigest() != preview.get("document_sha256")
            or not preview.get("input_sha256") or not preview.get("unresolved_dependencies")):
        raise FormFieldError("Unverified internal draft controls")

    # Retain exact bytes, scope, financial controls, open dependencies and
    # lineage digests. Receipts and other raw source documents stay separate.
    packet = {
        "schema": "payroll-internal-draft-xml-v1",
        "document_type": mode,
        "schema_sha256": HASHES[code],
        "common_types_sha256": HASHES["common_types"],
        "field_contract_sha256": CONTRACT_SHA256,
        "preview": {key: value for key, value in preview.items() if key != "xml"},
        "xml_base64": b64encode(xml).decode("ascii"),
    }
    content = json.dumps(packet, ensure_ascii=False, sort_keys=True,
                         separators=(",", ":"), allow_nan=False).encode("utf-8")
    return DraftArchive(content, sha256(content).hexdigest())


async def verify_draft_archive(db, *, content: bytes, trusted_sha256: str, **sources) -> bool:
    """Verify the detached fingerprint AND independently reproduce the packet.

    Load the expected fingerprint and declared sources separately from the
    archive. The renderer re-reads ERP draft/period/company data. A mismatch
    (including source drift) fails without altering the retained document.
    """
    if (type(content) is not bytes or not content or type(trusted_sha256) is not str
            or not re.fullmatch(r"[a-f0-9]{64}", trusted_sha256)
            or not compare_digest(sha256(content).hexdigest(), trusted_sha256)):
        raise FormFieldError("Unverified external archive fingerprint")
    # Never parse the supplied XML or use the supplied packet as a source.
    expected = await create_draft_archive(db, **sources)
    if not compare_digest(content, expected.content):
        raise FormFieldError("Archive differs from independently rendered sources")
    return True

"""Reproduce an ordered, detached register of v11 corrections against a read-only draft.

The register is supplied independently. Exact bytes do not establish completeness,
filing acceptance, issuer authenticity or signing authority. No automatic filing.
"""
from asyncio import to_thread
from base64 import b64encode
from hashlib import sha256
from hmac import compare_digest
import json
from typing import Literal
import xml.etree.ElementTree as ET

from pydantic import Field

from app.schemas.payroll_annex_archive import (
    Code, Deadline, Digest, Evidence, Previous, Receipt, Row, StrictInput,
)
from app.services.payroll_annex_correction_control import _index, _render_delta
from app.services.payroll_annex_retention import request_digest, require_empty_draft
from app.services.payroll_regulatory_draft_preview import draft_preview
from app.services.payroll_regulatory_draft_replacement import _check, _document, _lineage
from app.services.payroll_regulatory_form_document import build_original_form_preview
from app.services.payroll_regulatory_form_fields import _date


class Change(StrictInput):
    parent_sha256: Digest
    action: Literal["add", "remove", "replace", "amounts"]
    report_type: Literal["new", "correction"]
    tax_office_code: Code
    document_number: int = Field(ge=1, le=999999)
    rows: list[Row] = Field(max_length=10000, repr=False)


class FiledChange(Change):
    header: Row = Field(repr=False)
    document: Evidence = Field(repr=False)
    receipt: Receipt = Field(repr=False)


class History(StrictInput):
    kind: Literal["d1", "d5", "d6"]
    original: Previous = Field(repr=False)
    original_xml: Evidence = Field(repr=False)
    receipt: Receipt = Field(repr=False)
    deadline: Deadline = Field(repr=False)
    # Bound XSD invocations per request. Never silently truncate a longer history.
    steps: list[FiledChange] = Field(max_length=32, repr=False)

    def fingerprint(self):
        # Evidence excludes base64 from model_dump. Its digest is checked against the bytes separately.
        raw = json.dumps(self.model_dump(), sort_keys=True, ensure_ascii=False,
                         separators=(",", ":"), allow_nan=False).encode("utf-8")
        return sha256(raw).hexdigest()


class Proposal(Change):
    declaration: Row = Field(repr=False)


class HistoryPreview(StrictInput):
    history: History = Field(repr=False)
    trusted_history_sha256: Digest
    proposal: Proposal = Field(repr=False)


class HistoryReplay(HistoryPreview):
    trusted_result_sha256: Digest
    candidate_xml: Evidence = Field(repr=False)


def _record(document, receipt, rendered, used):
    actual, proof = document.decode(), receipt.decode()
    _document(actual, set())
    _document(proof, {"document_sha256", "received_on"})
    _check(compare_digest(actual["content"], rendered["xml"])
           and proof["document_sha256"] == actual["sha256"] == rendered["document_sha256"],
           "Document, archived XML and receipt must correspond")
    for item in (actual, proof):
        _check(item["sha256"] not in used, "Reused document or evidence")
        used.add(item["sha256"])
    return _date(proof["received_on"], "received_on")


def _unmarked(rows):
    _check(all("correction_marker" not in row for row in rows), "Unmarked effective rows required")


def _reproduce(data, draft):
    history = data.history
    kind = history.kind
    month = draft["draft_scope"]["reporting_month"]
    root = history.original.model_dump()
    _check(history.fingerprint() == data.trusted_history_sha256, "History register differs")
    _check(root["reporting_month"] == month and "predecessor_tax_number" not in root["header"],
           "Wrong period or unsupported succession")
    _unmarked(root["rows"])
    first = build_original_form_preview(kind, **root)
    _index(first)
    deadline = history.deadline.decode()
    due = _date(deadline["due_on"], "due_on")
    receipt = history.receipt.decode()
    used = {deadline["sha256"]}
    received = _record(history.original_xml, history.receipt, first, used)
    parent = first["document_sha256"]
    before, previous = root["rows"], first
    trail = []
    dependencies = set()
    for change in (*history.steps, data.proposal):
        _check(change.parent_sha256 == parent, "Missing, reordered or stale version")
        _unmarked(change.rows)
        if isinstance(change, FiledChange):
            header = change.header
            _check("predecessor_tax_number" not in header, "Unsupported succession in history")
            state = build_original_form_preview(
                kind, reporting_month=month, header=header, rows=change.rows or root["rows"],
                tax_office_code=change.tax_office_code, document_number=change.document_number)
            state.update(draft_scope=draft["draft_scope"], input_sha256=request_digest(change.model_dump()))
        else:
            header = change.declaration
            state = draft

        filed = _date(header["filing_date"], "filing_date")
        _check(received <= filed, "Next change precedes previous receipt")
        if change.rows:
            _index(state)
        # Original filing and deadline are checked against the root. A later
        # correction has its own receipt, which may legitimately postdate the deadline.
        lineage = _lineage(kind, month, change.report_type, root, first, ET.fromstring(state["xml"]),
                           receipt, deadline, None)
        lineage.update(parent_sha256=parent, history_sha256=data.trusted_history_sha256)
        delta = _render_delta(kind, change.report_type, change.action, dict(root, rows=before),
                              previous, state, change.rows, lineage)
        dependencies.update(delta["unresolved_dependencies"])
        if not isinstance(change, FiledChange):
            _check(delta["document_sha256"] not in used, "Proposed XML already present in history")
            break

        received = _record(change.document, change.receipt, delta, used)
        _check(filed <= received and (change.report_type != "new" or received <= due),
               "Inconsistent receipt chronology")
        parent = delta["document_sha256"]
        trail.append(dict(document_sha256=parent, receipt_sha256=change.receipt.sha256,
                          action=change.action, report_type=change.report_type,
                          effective_count=len(change.rows), signed_reconciliation=delta["signed_reconciliation"]))
        before = change.rows
        # Empty after-sets used the original rows solely to build a header.
        previous = state if before else dict(state, totals={}, row_count=0)

    dependencies.add("INDEPENDENT_COMPLETE_HISTORY_REVIEW")
    controls = dict(delta, history=trail, history_sha256=data.trusted_history_sha256,
                    issuer_authenticated=False, history_completeness_verified=False,
                    unresolved_dependencies=sorted(dependencies))
    xml = controls.pop("xml")
    _check(controls["official_generation"] == "BLOCKED" and controls["structure_valid"] is True
           and controls["regulator_accepted"] is controls["statutory_mapping_approved"] is False
           and controls["document_sha256"] == sha256(xml).hexdigest(), "Invalid preview controls")
    controls["result_sha256"] = request_digest(["internal-annex-history-v1", controls])
    reference = "internal-annex-history-v1.xml"
    if isinstance(data, HistoryReplay):
        _check(compare_digest(data.trusted_result_sha256, controls["result_sha256"])
               and data.candidate_xml.reference == reference
               and compare_digest(data.candidate_xml.decode()["content"], xml),
               "Independent replay does not match")
        return dict(controls, matched=True)
    return dict(controls, candidate_xml=dict(reference=reference, sha256=controls["document_sha256"],
                                             content_base64=b64encode(xml).decode("ascii")))


async def compare_history(db, *, company_id, report_id, data: HistoryPreview):
    """Use a current empty ERP draft, never a caller-selected company identifier."""
    _check(not (db.new or db.dirty or db.deleted), "Clean read session required")
    change = data.proposal
    draft = await draft_preview(db, company_id=company_id, report_id=report_id, kind=data.history.kind,
        declaration=change.declaration, rows=change.rows or data.history.original.rows,
        tax_office_code=change.tax_office_code, document_number=change.document_number)
    await require_empty_draft(db, company_id=company_id, report_id=report_id)
    return await to_thread(_reproduce, data, draft)

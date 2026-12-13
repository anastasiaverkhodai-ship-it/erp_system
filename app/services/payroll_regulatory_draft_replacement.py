"""Read-only, first row replacements for v11 D1/D5/D6 draft comparisons.

A PostgreSQL draft supplies the current company, period and document scope.
Compare a reproducible original to a full, position-aligned replacement.
An archive digest can prove byte equality only. Acceptance, succession,
deadline and signing authority require independent verification.
"""
from calendar import monthrange
from datetime import date
from decimal import Decimal
from hashlib import sha256
import xml.etree.ElementTree as ET

from app.services.payroll_regulatory_draft_preview import draft_preview
from app.services.payroll_regulatory_form_document import _elements, build_original_form_preview
from app.services.payroll_regulatory_form_fields import FormFieldError, _date, field_contract, map_review_row
from app.services.payroll_regulatory_xsd_contract import form_structure, validate_electronic_structure
from app.services.payroll_tax_policy_correction_source import source_hash


def _check(condition, reason):
    if not condition:
        raise FormFieldError(reason)


def _document(source, fields):
    """Check supplied bytes without returning private content or authenticating the issuer."""
    _check(type(source) is dict and set(source) == {"reference", "content", "sha256", *fields},
           "Exact archive particulars required")
    ref = source["reference"]
    raw = source["content"]
    _check(type(ref) is str and ref and ref == ref.strip() and len(ref) <= 500
           and type(raw) is bytes and 0 < len(raw) <= 4_000_000 and raw.strip()
           and type(source["sha256"]) is str and sha256(raw).hexdigest() == source["sha256"],
           "Missing or inconsistent archive evidence")
    return source_hash({key: value for key, value in source.items() if key != "content"})


def _lineage(kind, month, report_type, original, previous, current, receipt, deadline, succession):
    original_tin = original["header"]["company_tax_number"]
    tin = current.findtext("DECLARHEAD/TIN")
    receipt_hash = _document(receipt, {"document_sha256", "received_on"})
    deadline_hash = _document(deadline, {"due_on", "reporting_month"})
    _check(receipt["document_sha256"] == previous["document_sha256"]
           and deadline["reporting_month"] == month, "Receipt or deadline is outside original scope")
    _check(receipt["sha256"] != deadline["sha256"], "Receipt and deadline sources must be distinct")
    first = date.fromisoformat(month + "-01")
    end = first.replace(day=monthrange(first.year, first.month)[1])
    filed = _date(original["header"]["filing_date"], "filing_date")
    received = _date(receipt["received_on"], "received_on")
    due = _date(deadline["due_on"], "due_on")
    stamp = current.findtext("DECLARHEAD/D_FILL")
    when = date(int(stamp[4:]), int(stamp[2:4]), int(stamp[:2]))
    _check(end <= filed <= received <= min(when, due) and due > end,
           "Invalid original, receipt, deadline or replacement dates")
    _check((report_type == "new") == (when <= due), "Replacement type disagrees with supplied deadline")
    proof = dict(original_sha256=previous["document_sha256"], receipt_evidence_sha256=receipt_hash,
                 deadline_evidence_sha256=deadline_hash)
    if original_tin == tin:
        _check(succession is None, "Unused succession evidence")
    else:
        _check(report_type == "correction", "Successor requires a post-deadline amendment")
        proof["succession_evidence_sha256"] = _document(
            succession, {"predecessor_tax_number", "successor_tax_number", "effective_on"})
        _check(succession["predecessor_tax_number"] == original_tin
               and succession["successor_tax_number"] == tin
               and received <= _date(succession["effective_on"], "effective_on") <= when
               and succession["sha256"] not in (receipt["sha256"], deadline["sha256"]),
               "Succession parties, evidence or chronology do not match")
    return proof


def _changes(kind, report_type, month, before, after):
    """Use one-based original positions. Never silently infer independent insertions/deletions."""
    result, indices, dependencies = [], [], set()
    mechanism = "details" if (kind, report_type) == ("d1", "correction") else None
    marker = {"d1": "T1RXXXXG25", "d5": "T1RXXXXG20", "d6": "T1RXXXXG17"}[kind]
    fingerprints = [set(), set()]
    for index, pair in enumerate(zip(before, after, strict=True), 1):
        output = []
        for side, values in enumerate(pair):
            _check("correction_marker" not in values, "Row direction must be derived")
            mapped = map_review_row(kind, dict(values, correction_marker=1 - side),
                                    reporting_month=month, report_type=report_type, correction_kind=mechanism)
            dependencies.update(mapped["unresolved_dependencies"])
            cells = mapped["xml_fields"]
            digest = source_hash({key: value for key, value in cells.items() if key != marker})
            _check(digest not in fingerprints[side], "Ambiguous duplicate position in full statement")
            fingerprints[side].add(digest)
            output.append(cells)
        old, new = output
        if {**old, marker: "0"} == new:
            continue
        if mechanism:
            _check(all(old.get("T1RXXXXG" + n) == new.get("T1RXXXXG" + n)
                       for n in ("9", "16", "17", "18", "19", "20")),
                   "D1 monetary correction requires a separate type 2/3 workflow")
        indices.append(index)
        result.extend(output)
    _check(0 < len(result) <= 10000, "One to 5000 changed row pairs required")
    for cells in result:
        digest = source_hash({key: value for key, value in cells.items() if key != marker})
        _check(digest not in fingerprints[int(cells[marker])], "Reordered rows require explicit reconciliation")
    return result, indices, dependencies


def _totals(kind, original, replacement, rows):
    """Distinguish physical XML row sums from the economic change."""
    if kind != "d1":
        return {}, {}
    fields = field_contract(kind)["fields"]
    tags = {f["key"]: f["xml_tag"] for f in fields if f["section"] == "rows"}
    totals, changes = {}, {}
    for field in fields:
        if field["section"] != "totals":
            continue
        key = field["key"]
        amounts = [(Decimal(row[tags[key]]), row["T1RXXXXG25"]) for row in rows if tags[key] in row]
        delta = sum((-v if m == "1" else v for v, m in amounts), Decimal(0))
        expected = Decimal(replacement["totals"].get(key, "0")) - Decimal(original["totals"].get(key, "0"))
        _check(delta == expected, "D1 row movements differ from the full source totals")
        if amounts:
            totals[field["xml_tag"]] = format(sum(v for v, _ in amounts), ".2f")
            changes[key] = format(delta, ".2f")
    return totals, changes


async def draft_replacement_preview(db, *, company_id, report_id, kind, report_type, original,
                                    declaration, rows, receipt, deadline, tax_office_code,
                                    document_number=2, succession=None):
    """Preview replacements of a single original, never a partial history or an accepted filing.

    `original` is the full input to build_original_form_preview except kind.
    `rows` is the entire revised set in original order. Receipt, deadline
    and, where applicable, succession are supplied external evidence.
    """
    _check(kind in ("d1", "d5", "d6") and report_type in ("new", "correction"),
           "Explicit replacement type and annex required")
    _check(type(original) is dict and set(original) == {
        "reporting_month", "rows", "header", "tax_office_code", "document_number"}
        and type(original["header"]) is dict and "predecessor_tax_number" not in original["header"]
        and type(original["rows"]) in (list, tuple) and type(rows) in (list, tuple)
        and len(original["rows"]) == len(rows), "Complete position-aligned original and replacement required")
    previous = build_original_form_preview(kind, **original)
    draft = await draft_preview(db, company_id=company_id, report_id=report_id, kind=kind,
        declaration=declaration, rows=rows, tax_office_code=tax_office_code, document_number=document_number)
    month = draft["draft_scope"]["reporting_month"]
    _check(original["reporting_month"] == month, "Original and draft months differ")
    current = ET.fromstring(draft["xml"])
    lineage = _lineage(kind, month, report_type, original, previous, current, receipt, deadline, succession)
    changed, positions, dependencies = _changes(kind, report_type, month, original["rows"], rows)
    totals, delta = _totals(kind, previous, draft, changed)
    current.find("DECLARHEAD/C_DOC_STAN").text = "2" if report_type == "new" else "3"
    body = current.find("DECLARBODY")
    header_tags = {f["xml_tag"] for f in field_contract(kind)["fields"] if f["section"] == "header"}
    scalar = {node.tag: node.text for node in body if node.tag in header_tags and node.tag != "HZ"}
    scalar["HZN" if report_type == "new" else "HZU"] = "1"
    if succession is not None:
        scalar["HTIN1"] = original["header"]["company_tax_number"]
        dependencies.add("INDEPENDENT_SUCCESSION_DOCUMENT_REVIEW")
    scalar.update(totals)
    body.clear()
    for tag in _elements(form_structure(kind)["body"]):
        if tag in scalar:
            ET.SubElement(body, tag).text = scalar[tag]
        for number, row in enumerate(changed, 1):
            if tag in row:
                ET.SubElement(body, tag, ROWNUM=str(number)).text = row[tag]
    document = ET.tostring(current, encoding="utf-8", xml_declaration=True)
    validation = validate_electronic_structure(kind, document)
    dependencies.update(previous["unresolved_dependencies"])
    dependencies.update(draft["unresolved_dependencies"])
    dependencies.update({"AUTHENTIC_ACCEPTED_REPORT_ROW_LINEAGE", "INDEPENDENT_DEADLINE_REVIEW",
                         "CORRECTION_HEADER_AND_TOTALS_APPROVAL", "INDEPENDENT_SIGNING_AUTHORITY_REVIEW"})
    return dict(validation, status="INTERNAL_CANDIDATE_NOT_FOR_FILING", regulator_accepted=False,
                report_type=report_type, draft_scope=draft["draft_scope"], xml=document, source_proof=lineage,
                input_sha256=source_hash([draft["input_sha256"], report_type, lineage]),
                original_positions=positions, row_count=len(changed), physical_totals=totals,
                signed_reconciliation=delta, unresolved_dependencies=sorted(dependencies))


async def verify_draft_replacement(db, *, candidate, **inputs):
    """Rebuild from the reviewer's own sources. A newly hashed edit is insufficient."""
    expected = await draft_replacement_preview(db, **inputs)
    _check(type(candidate) is dict and type(candidate.get("xml")) is bytes and candidate == expected
           and candidate.get("regulator_accepted") is False and candidate.get("statutory_mapping_approved") is False
           and source_hash({k: v for k, v in candidate.items() if k != "xml"})
           == source_hash({k: v for k, v in expected.items() if k != "xml"}),
           "Replacement candidate differs from the original or the draft")
    return True

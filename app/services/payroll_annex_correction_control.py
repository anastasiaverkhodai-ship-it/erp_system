"""First one-direction correction of a reproducible D1, D5 or D6 original.

Both inventories must be complete. Compare physical rows without guessing
identities or pairings. A matching original and receipt digest do not prove
acceptance, issuer identity, or completeness of the filing history.
"""
from asyncio import to_thread
from hmac import compare_digest
import xml.etree.ElementTree as ET

from app.services.payroll_annex_d1_amounts import amount_changes, check_detail_balances
from app.services.payroll_annex_retention import request_digest, require_empty_draft
from app.services.payroll_regulatory_draft_preview import draft_preview
from app.services.payroll_regulatory_draft_replacement import _changes, _check, _lineage, _totals
from app.services.payroll_regulatory_form_document import _elements, build_original_form_preview
from app.services.payroll_regulatory_form_fields import field_contract, map_review_row
from app.services.payroll_regulatory_xsd_contract import form_structure, validate_electronic_structure


_MARKERS = {"d1": "T1RXXXXG25", "d5": "T1RXXXXG20", "d6": "T1RXXXXG17"}


def _index(document):
    """Match complete tuples of rendered cells, independent of physical row order."""
    rows = [{} for _ in range(document["row_count"])]
    body = ET.fromstring(document["xml"]).find("DECLARBODY")
    for cell in body:
        if "ROWNUM" in cell.attrib:
            rows[int(cell.attrib["ROWNUM"]) - 1][cell.tag] = cell.text
    result = {tuple(sorted(row.items())): position for position, row in enumerate(rows, 1)}
    _check(len(result) == len(rows) and all(rows), "Ambiguous duplicate physical row")
    return result


def _movements(kind, action, report_type, month, previous, draft, before, after):
    old, new = _index(previous) if before else {}, _index(draft) if after else {}
    adding = action == "add"
    full, unchanged, source = (new, old, after) if adding else (old, new, before)
    _check(unchanged.keys() < full.keys(), "Expected an exact one-direction change")
    marker = _MARKERS[kind]
    cells, positions, dependencies = [], [], set()
    for signature, number in full.items():
        if signature in unchanged:
            continue
        row = dict(source[number - 1], correction_marker=int(not adding))
        mapped = map_review_row(kind, row, reporting_month=month, report_type=report_type)
        expected = dict(signature)
        expected[marker] = "0" if adding else "1"
        _check(mapped["xml_fields"] == expected, "Movement changed the physical source cells")
        cells.append(expected)
        positions.append(number)
        dependencies.update(mapped["unresolved_dependencies"])
    return cells, positions, dependencies


def _render(kind, mode, action, original, previous, draft, rows, receipt, deadline, succession):
    month = draft["draft_scope"]["reporting_month"]
    _check(original["reporting_month"] == month, "The original belongs to another month")
    current = ET.fromstring(draft["xml"])
    lineage = _lineage(kind, month, mode, original, previous, current, receipt, deadline, succession)
    return _render_delta(kind, mode, action, original, previous, draft, rows, lineage, succession)


def _render_delta(kind, mode, action, original, previous, draft, rows, lineage, succession=None):
    """Render from the last effective inventory. The caller verifies the document history."""
    month = draft["draft_scope"]["reporting_month"]
    current = ET.fromstring(draft["xml"])
    before = original["rows"]
    if action == "amounts":
        _check(kind == "d1" and mode == "correction", "Late D1 amount differences only")
        changed, positions, dependencies, totals, signed = amount_changes(month, before, rows, previous, draft)
    else:
        if action == "replace":
            _check(len(before) == len(rows) > 0, "Complete aligned inventories required")
            changed, positions, dependencies = _changes(kind, mode, month, before, rows)
            if kind == "d1" and mode == "correction":
                check_detail_balances(before, rows)
        else:
            _check(action in ("add", "remove") and not (kind == "d1" and mode == "correction"),
                   "Invalid movement mechanism")
            changed, positions, dependencies = _movements(
                kind, action, mode, month, previous, draft, before, rows)
        # When all rows are removed the draft provided only a checked header.
        totals, signed = _totals(kind, previous, draft if rows else {"totals": {}}, changed)
    current.find("DECLARHEAD/C_DOC_STAN").text = "2" if mode == "new" else "3"
    body = current.find("DECLARBODY")
    headers = {f["xml_tag"] for f in field_contract(kind)["fields"] if f["section"] == "header"}
    scalar = {x.tag: x.text for x in body if x.tag in headers and x.tag != "HZ"}
    scalar["HZN" if mode == "new" else "HZU"] = "1"
    if succession is not None:
        scalar["HTIN1"] = original["header"]["company_tax_number"]
        dependencies.add("INDEPENDENT_SUCCESSION_DOCUMENT_REVIEW")
    scalar.update(totals)
    body.clear()
    for tag in _elements(form_structure(kind)["body"]):
        if tag in scalar:
            ET.SubElement(body, tag).text = scalar[tag]
        for position, row in enumerate(changed, 1):
            if tag in row:
                ET.SubElement(body, tag, ROWNUM=str(position)).text = row[tag]
    xml = ET.tostring(current, encoding="utf-8", xml_declaration=True)
    validation = validate_electronic_structure(kind, xml)
    dependencies.update(draft["unresolved_dependencies"])
    dependencies.update(previous["unresolved_dependencies"])
    dependencies.update({"AUTHENTIC_ACCEPTED_REPORT_ROW_LINEAGE", "INDEPENDENT_DEADLINE_REVIEW",
                         "CORRECTION_HEADER_AND_TOTALS_APPROVAL", "INDEPENDENT_SIGNING_AUTHORITY_REVIEW"})
    return dict(validation, status="INTERNAL_CANDIDATE_NOT_FOR_FILING", regulator_accepted=False,
                draft_scope=draft["draft_scope"], report_type=mode, action=action,
                original_positions=positions if action != "add" else [],
                revised_positions=positions if action != "remove" else [],
                original_count=len(original["rows"]), revised_count=len(rows), row_count=len(changed),
                physical_totals=totals, signed_reconciliation=signed, source_proof=lineage, xml=xml,
                input_sha256=request_digest([draft["input_sha256"], lineage, mode, action, original, rows]),
                unresolved_dependencies=sorted(dependencies))


async def draft_movement_preview(db, *, company_id, report_id, kind, report_type, action, original,
                                 original_xml, rows, declaration, receipt, deadline, tax_office_code,
                                 document_number=2, succession=None):
    """Preview additions OR removals. Never file, persist, mutate or authorize a correction.

    original_xml is the exact archived original, not an operator-supplied
    total or a replacement delta. rows is the full proposed final inventory.
    An empty list means remove all rows, never an omitted inventory.
    """
    _check(type(kind) is str and kind in _MARKERS and report_type in ("new", "correction")
           and action in ("add", "remove"), "Expected one annex, document type and direction")
    _check(not (kind == "d1" and report_type == "correction"),
           "Post-deadline D1 requires separate details or type 2/3 treatment")
    _check(type(original) is dict and set(original) == {
        "reporting_month", "rows", "header", "tax_office_code", "document_number"}
        and type(original["header"]) is dict and "predecessor_tax_number" not in original["header"]
        and type(original_xml) is bytes and 0 < len(original_xml) <= 4_000_000,
        "Complete original and exact XML required")
    for inventory in (original["rows"], rows):
        _check(type(inventory) in (tuple, list) and len(inventory) <= 10000 and all(
            type(row) is dict and "correction_marker" not in row for row in inventory),
            "Complete unmarked inventory required")
    _check(bool(original["rows"]) and (bool(rows) or action == "remove"), "Missing source rows")
    _check(not (db.new or db.dirty or db.deleted), "Clean read session required")
    previous = await to_thread(build_original_form_preview, kind, **original)
    _check(compare_digest(original_xml, previous["xml"]), "Archived original does not match the supplied rows")
    # Use the original rows solely to render the authenticated current header
    # when the actual after-set is empty. No fictitious row is ever inserted.
    draft = await draft_preview(db, company_id=company_id, report_id=report_id, kind=kind,
        declaration=declaration, rows=rows or original["rows"], tax_office_code=tax_office_code,
        document_number=document_number)
    await require_empty_draft(db, company_id=company_id, report_id=report_id)
    return await to_thread(_render, kind, report_type, action, original, previous, draft, rows,
                           receipt, deadline, succession)


async def verify_draft_movement(db, *, candidate, **sources):
    """Rebuild from the reviewer's own sources and compare the entire typed envelope."""
    expected = await draft_movement_preview(db, **sources)
    _check(type(candidate) is dict and type(candidate.get("xml")) is bytes and candidate == expected
           and request_digest(candidate) == request_digest(expected),
           "Correction candidate differs from the independently reproduced result")
    return True

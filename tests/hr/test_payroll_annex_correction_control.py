"""Synthetic October 2026 movements. Real XSD validation, no database access."""
from copy import deepcopy
from hashlib import sha256
from unittest.mock import AsyncMock
import xml.etree.ElementTree as ET

import pytest

from app.services.payroll_annex_correction_control import draft_movement_preview, verify_draft_movement
from app.services.payroll_regulatory_form_document import build_original_form_preview
from app.services.payroll_regulatory_form_fields import FormFieldError
from test_payroll_regulatory_draft_archive import example
from test_payroll_regulatory_form_fields import row


pytestmark = pytest.mark.asyncio


def _evidence(label, **fields):
    content = b"SYNTHETIC " + label.encode()
    return dict(reference="SYNTHETIC " + label, content=content, sha256=sha256(content).hexdigest(), **fields)


def _case(kind="d5", action="add", mode="new"):
    db, source, args = example()
    db.new = db.dirty = db.deleted = ()
    db.scalar = AsyncMock(return_value=None)
    original = dict(reporting_month="2026-10", rows=[row(kind)], tax_office_code="2601", document_number=1,
                    header=dict(args["declaration"], company_name=source.name, company_tax_number=source.edrpou))
    previous = build_original_form_preview(kind, **original)
    args.update(kind=kind, report_type=mode, action=action, original=original, original_xml=previous["xml"],
                receipt=_evidence("receipt", document_sha256=previous["document_sha256"], received_on="2026-11-04"),
                deadline=_evidence("deadline", reporting_month="2026-10", due_on="2026-11-20"),
                rows=[dict(row(kind), insured_identity="0012345679"), row(kind)] if action == "add" else [])
    args["declaration"]["filing_date"] = "2026-11-20" if mode == "new" else "2026-11-21"
    return db, args


@pytest.mark.parametrize("kind,mode", [
    ("d1", "new"), ("d5", "new"), ("d6", "new"), ("d5", "correction"), ("d6", "correction"),
])
@pytest.mark.parametrize("direction", ["add", "remove"])
async def test_exact_delta_including_empty_final_set(kind, mode, direction):
    db, args = _case(kind, direction, mode)
    result = await draft_movement_preview(db, **args)
    assert result["row_count"] == 1 and result["original_count"] == 1
    assert result["revised_count"] == (2 if direction == "add" else 0)
    assert result["structure_valid"] and result["official_generation"] == "BLOCKED"
    assert result["regulator_accepted"] is result["statutory_mapping_approved"] is False
    assert result["original_positions"] == ([1] if direction == "remove" else [])
    assert result["revised_positions"] == ([1] if direction == "add" else [])
    root = ET.fromstring(result["xml"])
    marker = {"d1": "25", "d5": "20", "d6": "17"}[kind]
    assert root.findtext("DECLARBODY/T1RXXXXG" + marker) == ("0" if direction == "add" else "1")
    assert root.findtext("DECLARHEAD/C_DOC_STAN") == ("2" if mode == "new" else "3")
    if kind == "d1":
        assert result["physical_totals"]["R01G20"] == "2200.00"
        assert result["signed_reconciliation"]["usc_accrued"] == (
            "2200.00" if direction == "add" else "-2200.00")
    else:
        assert result["physical_totals"] == result["signed_reconciliation"] == {}


@pytest.mark.parametrize("kind", ["d1", "d5", "d6"])
async def test_duplicates_mixed_changes_and_markers_are_not_guessed(kind):
    db, args = _case(kind)
    first, unchanged = args["rows"]
    for rows in ([first, first, unchanged], [first], [unchanged], None,
                 [dict(first, correction_marker=0), unchanged]):
        with pytest.raises(FormFieldError):
            await draft_movement_preview(db, **dict(args, rows=rows))
    with pytest.raises(FormFieldError):
        await draft_movement_preview(db, **dict(args, action="remove"))


@pytest.mark.parametrize("direction", ["add", "remove"])
async def test_late_d1_requires_its_own_workflow(direction):
    db, args = _case("d1", direction, "correction")
    with pytest.raises(FormFieldError, match="type 2/3"):
        await draft_movement_preview(db, **args)


async def test_complete_replay_rejects_resealed_bytes_changed_receipts_and_status():
    db, args = _case()
    original = deepcopy(args)
    candidate = await draft_movement_preview(db, **args)
    assert await verify_draft_movement(db, candidate=candidate, **args)
    changed = candidate["xml"].replace(b">0012345679<", b">0012345670<")
    assert changed != candidate["xml"]
    for changes in (dict(xml=changed, document_sha256=sha256(changed).hexdigest()),
                    dict(regulator_accepted=0), dict(revised_positions=[2]), dict(official_generation="OPEN")):
        with pytest.raises(FormFieldError):
            await verify_draft_movement(db, candidate=dict(candidate, **changes), **args)
    altered = dict(args, receipt=dict(args["receipt"], reference="Different record"))
    with pytest.raises(FormFieldError):
        await verify_draft_movement(db, candidate=candidate, **altered)
    assert args == original


async def test_bad_evidence_does_not_render_a_delta():
    db, args = _case()
    for changes in (dict(receipt=None), dict(receipt=dict(args["receipt"], document_sha256="0" * 64)),
                    dict(receipt=dict(args["receipt"], received_on="2026-11-02")),
                    dict(deadline=dict(args["deadline"], due_on="2026-11-19")),
                    dict(deadline=dict(args["deadline"], reporting_month="2026-09")),
                    dict(original_xml=args["original_xml"] + b"\\n"), dict(action="replace")):
        with pytest.raises(FormFieldError):
            await draft_movement_preview(db, **dict(args, **changes))
    db.scalar.return_value = 8
    with pytest.raises(FormFieldError):
        await draft_movement_preview(db, **args)

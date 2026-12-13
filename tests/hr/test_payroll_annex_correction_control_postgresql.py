"""Independent inserts/removals on isolated PostgreSQL draft scopes. Synthetic evidence."""
from copy import deepcopy
from hashlib import sha256
import os
import xml.etree.ElementTree as ET

import pytest
from sqlalchemy.ext.asyncio import async_sessionmaker

from app.services.payroll_annex_correction_control import draft_movement_preview, verify_draft_movement
from app.services.payroll_regulatory_form_document import build_original_form_preview
from app.services.payroll_regulatory_form_fields import FormFieldError
from test_payroll_regulatory_artifact_postgresql import employee_engine, tax_engine, psp_engine, artifact_engine
from test_payroll_regulatory_conditional_draft_postgresql import draft_case, still_draft
from test_payroll_regulatory_draft_replacement_postgresql import comparison, inputs


pytestmark = [pytest.mark.asyncio, pytest.mark.skipif(
    os.environ.get("RUN_POSTGRES_E2E") != "1", reason="Disposable PostgreSQL required")]


@pytest.mark.parametrize("kind,mode", [
    ("d1", "new"), ("d5", "new"), ("d6", "new"), ("d5", "correction"), ("d6", "correction"),
    ("d5", "successor"), ("d6", "successor"),
])
@pytest.mark.parametrize("direction", ["add", "remove"])
async def test_delta_matches_full_original_and_unmodified_postgresql_draft(artifact_engine, kind, mode, direction):
    sessions = async_sessionmaker(artifact_engine, expire_on_commit=False)
    async with sessions() as db:
        report, args = await draft_case(db, kind, inputs(kind))
        request = comparison(kind, mode, args)
        before = request["original"]["rows"]
        original = build_original_form_preview(kind, **request["original"])
        if direction == "add":
            # The original rows are reordered. Only the two distinct new rows belong in the XML.
            rows = [before[1], dict(before[0], insured_identity="0012345680"),
                    before[0], dict(before[1], insured_identity="0012345681")]
        else:
            rows = [before[0]]
        request.update(original_xml=original["xml"], rows=deepcopy(rows), action=direction)
        independent = deepcopy(request)
        candidate = await draft_movement_preview(db, **request)
        assert independent == request
        assert candidate["source_proof"]["original_sha256"] == request["receipt"]["document_sha256"]
        assert ("succession_evidence_sha256" in candidate["source_proof"]) == (mode == "successor")
        assert candidate["official_generation"] == "BLOCKED" and candidate["structure_valid"]
        assert candidate["statutory_mapping_approved"] is candidate["regulator_accepted"] is False
        assert candidate["draft_scope"]["report_id"] == report.id
        assert candidate["document_sha256"] == sha256(candidate["xml"]).hexdigest()
        assert candidate["revised_positions"] == ([2, 4] if direction == "add" else [])
        assert candidate["original_positions"] == ([2] if direction == "remove" else [])
        assert candidate["row_count"] == (2 if direction == "add" else 1)
        body = ET.fromstring(candidate["xml"]).find("DECLARBODY")
        assert body.findtext("HNAME") == "SYNTHETIC <Company> & «Native XML»"
        assert body.findtext("HTIN") == "98765432" and body.find("HZ") is None
        assert body.findtext("HTIN1") == ("12345678" if mode == "successor" else None)
        assert body.findtext("HZN" if mode == "new" else "HZU") == "1"
        identity, marker = {"d1": ("7S", "25"), "d5": ("8S", "20"), "d6": ("6S", "17")}[kind]
        expected = ["0012345680", "0012345681"] if direction == "add" else ["0012345678"]
        assert [x.text for x in body.findall("T1RXXXXG" + identity)] == expected
        assert [x.text for x in body.findall("T1RXXXXG" + marker)] == (
            ["0", "0"] if direction == "add" else ["1"])
        if kind == "d1":
            assert body.findtext("R01G20") == ("4400.00" if direction == "add" else "2200.00")
            assert candidate["signed_reconciliation"]["usc_accrued"] == (
                "4400.00" if direction == "add" else "-2200.00")
            assert body.find("R01G19") is None
        await still_draft(db, report)

    async with sessions() as db:
        assert await verify_draft_movement(db, candidate=candidate, **independent)
        with pytest.raises(FormFieldError):
            await draft_movement_preview(db, **dict(independent, company_id=args["company_id"] + 100000))
        with pytest.raises(FormFieldError):
            await draft_movement_preview(db, **dict(independent, receipt=dict(
                independent["receipt"], document_sha256="a" * 64)))
        if mode == "successor":
            with pytest.raises(FormFieldError):
                await draft_movement_preview(db, **dict(independent, succession=None))
        await still_draft(db, await db.get(type(report), args["report_id"]))

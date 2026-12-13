"""Synthetic declarations and receipts, actual draft reads in an isolated database."""
from base64 import b64decode, b64encode
from copy import deepcopy
from hashlib import sha256
import json
import os

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from app.services.payroll_regulatory_draft_archive import create_draft_archive, verify_draft_archive
from app.services.payroll_regulatory_form_fields import FormFieldError
from app.services.payroll_regulatory_xsd_contract import FORMS, HASHES
from test_payroll_regulatory_artifact_postgresql import employee_engine, tax_engine, psp_engine, artifact_engine
from test_payroll_regulatory_conditional_draft_postgresql import draft_case, still_draft
from test_payroll_regulatory_draft_replacement_postgresql import comparison, inputs


pytestmark = [pytest.mark.asyncio, pytest.mark.skipif(
    os.environ.get("RUN_POSTGRES_E2E") != "1", reason="Disposable PostgreSQL required")]


@pytest.mark.parametrize("kind", ["d1", "d5", "d6"])
@pytest.mark.parametrize("mode", ["original", "new", "correction", "successor"])
async def test_exact_replay_and_substitution(artifact_engine, kind, mode):
    async with AsyncSession(artifact_engine, expire_on_commit=False) as db:
        report, args = await draft_case(db, kind, inputs(kind))
        request = args if mode == "original" else comparison(kind, mode, args)
        independent = deepcopy(request)
        saved = await create_draft_archive(db, **request)
        assert request == independent
        await still_draft(db, report)

    # Read the committed draft from a separate session. The source inputs
    # are supplied independently and are never extracted from the packet.
    async with AsyncSession(artifact_engine, expire_on_commit=False) as db:
        assert await verify_draft_archive(
            db, content=saved.content, trusted_sha256=saved.archive_sha256, **independent)
        packet = json.loads(saved.content)
        assert packet["schema"] == "payroll-internal-draft-xml-v1"
        assert packet["document_type"] == ("correction" if mode == "successor" else mode)
        assert packet["schema_sha256"] == HASHES[FORMS[kind]]
        assert packet["common_types_sha256"] == HASHES["common_types"]
        meta = packet["preview"]
        assert meta["official_generation"] == "BLOCKED"
        assert meta["statutory_mapping_approved"] is meta["regulator_accepted"] is False
        assert meta["draft_scope"]["report_id"] == report.id
        assert meta["draft_scope"]["company_id"] == independent["company_id"]
        assert meta["draft_scope"]["kind"] == kind
        assert meta["draft_scope"]["reporting_month"] == "2026-09"
        xml = b64decode(packet["xml_base64"], validate=True)
        assert sha256(xml).hexdigest() == meta["document_sha256"]
        if mode != "original":
            assert meta["source_proof"]["original_sha256"] == independent["receipt"]["document_sha256"]
            assert "receipt_evidence_sha256" in meta["source_proof"]
            assert "deadline_evidence_sha256" in meta["source_proof"]
            assert ("succession_evidence_sha256" in meta["source_proof"]) == (mode == "successor")
            assert meta["original_positions"] == [2]
            assert independent["receipt"]["content"] not in saved.content
            if kind == "d1":
                assert meta["physical_totals"]["R01G20"] == "4400.00"
                assert meta["signed_reconciliation"]["usc_accrued"] == "0.00"
        elif kind == "d1":
            assert meta["totals"]["usc_accrued"] == "4400.00"

        # Independently rehash the forged archive, including its modified XML.
        # Neither an internally consistent edit nor a changed external digest
        # can replace a fresh reconstruction against the actual source.
        changed = xml.replace(b"SYNTHETIC director", b"UNVERIFIED director")
        assert changed != xml
        packet["xml_base64"] = b64encode(changed).decode("ascii")
        meta["document_sha256"] = sha256(changed).hexdigest()
        forged = json.dumps(packet, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()
        with pytest.raises(FormFieldError, match="external archive fingerprint"):
            await verify_draft_archive(db, content=forged, trusted_sha256=saved.archive_sha256, **independent)
        with pytest.raises(FormFieldError, match="independently rendered"):
            await verify_draft_archive(db, content=forged, trusted_sha256=sha256(forged).hexdigest(), **independent)

        changed_inputs = deepcopy(independent)
        if mode == "original":
            changed_inputs["declaration"]["director_name"] = "Changed director"
        else:
            # Even a new external receipt reference with identical XML changes the archive.
            changed_inputs["receipt"]["reference"] += "-changed"
        with pytest.raises(FormFieldError, match="independently rendered"):
            await verify_draft_archive(db, content=saved.content, trusted_sha256=saved.archive_sha256, **changed_inputs)
        with pytest.raises(FormFieldError, match="Matching draft not found"):
            await verify_draft_archive(db, content=saved.content, trusted_sha256=saved.archive_sha256,
                                       **dict(independent, company_id=independent["company_id"] + 100000))
        assert not db.new and not db.dirty and not db.deleted
        current = await db.get(type(report), report.id)
        await still_draft(db, current)

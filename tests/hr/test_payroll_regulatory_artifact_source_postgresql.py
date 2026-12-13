"""Cross-check internal only 4DF v1 cells on a disposable migrated fixture."""
from copy import deepcopy
from datetime import date
from hashlib import sha256
import os
from types import SimpleNamespace
import xml.etree.ElementTree as ET

import pytest
from sqlalchemy import insert, select, text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.payroll_regulatory_artifact import PayrollRegulatoryArtifact as Artifact
from app.services.payroll_disbursement_service import reverse_payroll_disbursement_journal
from app.services.payroll_regulatory_artifact_service import (
    RegulatoryArtifactError, read_regulatory_artifact, verify_retained_artifact,
)
from app.services.payroll_regulatory_xsd_contract import validate_electronic_structure
from app.services.payroll_tax_policy_correction_source import source_hash
from test_payroll_regulatory_artifact_postgresql import (
    employee_engine, tax_engine, psp_engine, artifact_engine, _install_guard_migration,
    setup, report, request, persist,
)

pytestmark = [pytest.mark.asyncio, pytest.mark.skipif(
    os.getenv("RUN_POSTGRES_E2E") != "1", reason="Requires isolated PostgreSQL")]


def tamper(source, key):
    row = deepcopy(source)
    xml = ET.fromstring(row["xml_bytes"])
    head, body = xml
    transport = {"C_DOC_CNT": "2", "C_REG": "25", "C_RAJ": "2",
                 "C_DOC_TYPE": "1", "D_FILL": "20102026"}
    if key in transport:
        head.find(key).text = transport[key]
    elif key == "director":
        body.find("HBOS").text = row["source_snapshot"]["header"]["director_name"] = "SYNTHETIC other"
    elif key == "reference":
        row["source_snapshot"]["header_provenance"]["territorial_code"]["source_reference"] = "different"
    elif key == "employees":
        row["source_snapshot"]["header_provenance"]["employment_count"]["employee_ids"] = []
    elif key == "unexpected":
        row["source_snapshot"]["header_provenance"]["other"] = {}
    elif key == "missing":
        del row["source_snapshot"]["header_provenance"]["company_tax_number"]
    elif key == "envelope":
        xml.set("unexpected", "1")
    elif key == "line":
        cell = body.find("T1RXXXXG03A")
        shadow = deepcopy(cell)
        shadow.set("ROWNUM", "3")
        body.insert(list(body).index(cell) + 1, shadow)
    elif key == "totals":
        body.find("R01G03A").text = "4000.01"
    else:
        raise AssertionError(key)
    raw = ET.tostring(xml, encoding="utf-8", xml_declaration=True)
    if key in {"C_DOC_CNT", "C_REG", "C_RAJ", "D_FILL", "director", "totals"}:
        assert validate_electronic_structure("4df", raw)["structure_valid"]
    row["xml_bytes"] = raw
    row["manifest"]["render"]["document_sha256"] = sha256(raw).hexdigest()
    row["xml_sha256"] = row["manifest"]["xml_sha256"] = sha256(raw).hexdigest()
    row["source_sha256"] = row["manifest"]["source_sha256"] = source_hash(row["source_snapshot"])
    row["artifact_sha256"] = source_hash(row["manifest"])
    assert row["artifact_sha256"] != source["artifact_sha256"]
    return row


async def test_retained_transport_declaration_and_rows_bound_to_original_and_correction(artifact_engine):
    async with AsyncSession(artifact_engine) as db:
        assert (await db.scalar(text("SELECT current_database()"))).startswith("erp_r3_copy_")
    for filename in ("p13xmlmeta261212_internal_xml_metadata.py", "p13xmlsrc261212_retained_4df_source.py"):
        await _install_guard_migration(artifact_engine, filename)
    async with AsyncSession(artifact_engine, expire_on_commit=False) as db:
        case = await setup(db, paid=True, combined=True)
        company_id = case.company.id
        async with db.begin_nested() as trial:
            initial = await persist(db, case)
            cols = [c for c in Artifact.__table__.columns if c.name not in {"id", "created_at"}]
            original = dict((await db.execute(select(*cols).where(
                Artifact.id == initial["id"]))).mappings().one())
            await trial.rollback()
        assert initial["row_count"] == 2
        failures = {
            "C_DOC_CNT": "transport", "C_REG": "transport", "C_RAJ": "transport",
            "C_DOC_TYPE": "transport", "D_FILL": "transport", "director": "declaration",
            "employees": "declaration", "missing": "declaration", "unexpected": "declaration",
            "envelope": "transport", "reference": "declaration", "line": "cell outside", "totals": "XML physical total",
        }
        for key, reason in failures.items():
            altered = tamper(original, key)
            with pytest.raises(DBAPIError, match=reason) as failure:
                async with db.begin_nested():
                    await db.execute(insert(Artifact.__table__).values(**altered))
            if key != "totals":
                assert failure.value.orig.sqlstate == "23514"
            with pytest.raises(RegulatoryArtifactError):
                verify_retained_artifact(SimpleNamespace(**altered))
        assert await db.scalar(select(Artifact.id).where(Artifact.company_id == company_id)) is None
        first = await persist(db, case)
        await db.commit()
        for payment in case.payments:
            await reverse_payroll_disbursement_journal(db, company_id=company_id,
                payroll_disbursement_id=payment.id, reversal_date=date(2026, 9, 30),
                reversed_by=case.creator.id)
        await db.commit()
        correction = await report(db, case)
        second = await persist(db, case, report_id=correction.id,
            data=request(case, key="SYNTHETIC-retained-source-correction",
                         previous=first["id"], document_type="correction"))
        assert second["official_generation"] == "BLOCKED" and not second["statutory_mapping_approved"]
        await db.commit()
    async with AsyncSession(artifact_engine) as db:
        saved = await read_regulatory_artifact(db, company_id=company_id, artifact_id=second["id"])
        prior = await read_regulatory_artifact(db, company_id=company_id, artifact_id=first["id"])
        assert saved.previous_sha256 == prior.artifact_sha256
        assert bytes(prior.xml_bytes) == bytes(original["xml_bytes"])
        assert saved.version == 2 and prior.version == 1
        root = ET.fromstring(saved.xml_bytes)
        assert root.findtext("DECLARHEAD/C_DOC_CNT") == "1"
        assert root.findtext("DECLARHEAD/D_FILL") == root.findtext("DECLARBODY/HFILL") == "19102026"
        assert root.findtext("DECLARBODY/HZU") == "1"
        assert root.findtext("DECLARBODY/R01G03A") == "8000.00"
        assert root.findtext("DECLARBODY/R01G03") == "4000.00"
        assert [x.text for x in root.findall("DECLARBODY/T1RXXXXG09")] == ["1", "1", "0", "0"]
        assert saved.manifest["render"]["signed_reconciliation"]["gross_paid"] == "-4000.00"


async def test_4df_declared_accountant_combined_relief_and_new_document(artifact_engine):
    """Fixed September example. Counts are employees, not contracts or PSP rows."""
    for filename in ("p13xmlmeta261212_internal_xml_metadata.py", "p13xmlsrc261212_retained_4df_source.py"):
        await _install_guard_migration(artifact_engine, filename)
    async with AsyncSession(artifact_engine, expire_on_commit=False) as db:
        case = await setup(db, paid=True, combined=True)
        company_id = case.company.id
        original = await persist(db, case)
        await db.commit()
        for payment in case.payments:
            await reverse_payroll_disbursement_journal(db, company_id=company_id,
                payroll_disbursement_id=payment.id, reversal_date=date(2026, 9, 30),
                reversed_by=case.creator.id)
        await db.commit()
        new_report = await report(db, case)
        data = request(case, key="SYNTHETIC-updated-retained", previous=original["id"], document_type="new")
        payload = data.model_dump()
        payload["document_number"] = 17
        payload["header"].update(accountant_identity="0123456789",
                                 accountant_name="SYNTHETIC accountant", report_number=4)
        updated = await persist(db, case, report_id=new_report.id, data=type(data).model_validate(payload))
        assert not updated["regulator_accepted"] and updated["official_generation"] == "BLOCKED"
        await db.commit()
    async with AsyncSession(artifact_engine) as db:
        old = await read_regulatory_artifact(db, company_id=company_id, artifact_id=original["id"])
        current = await read_regulatory_artifact(db, company_id=company_id, artifact_id=updated["id"])
        old_body = ET.fromstring(old.xml_bytes).find("DECLARBODY")
        assert old_body.findtext("HZ") == "1"
        assert old_body.find("HBUH") is None and old_body.find("HKBUH") is None
        head, body = ET.fromstring(current.xml_bytes)
        assert head.findtext("C_DOC_CNT") == "17" and head.findtext("C_DOC_STAN") == "2"
        assert body.findtext("HZN") == "1" and body.find("HZU") is None
        assert body.findtext("HZY") == "2026"
        assert body.findtext("HZM") == "9"
        assert body.findtext("HNAME") == case.company.name
        assert body.findtext("HTIN") == "98765432"
        assert body.findtext("HFILL") == "19102026"
        assert body.findtext("HKBOS") == "0012345678"
        assert body.findtext("HBOS") == "SYNTHETIC supplied signatory"
        assert body.findtext("HKBUH") == "0123456789"
        assert body.findtext("HBUH") == "SYNTHETIC accountant"
        assert body.findtext("HNUM") == "4"
        assert body.findtext("HKATOTTG") == "UA80000000000093317"
        assert body.findtext("R00G01I") == "1"
        assert body.findtext("R00G02I") == "0"
        assert body.findtext("R01G03A") == "8000.00"
        assert body.findtext("R01G03") == "4000.00"
        assert body.findtext("R01G04A") == "0.00"
        assert body.findtext("R01G04") == "0.00"
        assert body.findtext("R01G5A") == "400.00"
        assert body.findtext("R01G5") == "0.00"
        rows = {}
        for cell in body:
            if "ROWNUM" in cell.attrib:
                position = int(cell.attrib["ROWNUM"])
                values = rows.setdefault(position, {})
                assert cell.tag not in values
                values[cell.tag] = cell.text
        assert set(rows) == {1, 2, 3, 4}
        for index, values in rows.items():
            assert values["T1RXXXXG02"] == "0012345678"
            assert values["T1RXXXXG05"] == "101"
            assert values["T1RXXXXG08"] == ("02" if index % 2 else "04")
            assert values["T1RXXXXG09"] == ("1" if index <= 2 else "0")
            assert "T1RXXXXG06D" not in values and "T1RXXXXG07D" not in values
            if index % 2:
                assert values["T1RXXXXG03A"] == "4000.00"
                assert values["T1RXXXXG03"] == ("4000.00" if index == 1 else "0.00")
                assert values["T1RXXXXG04A"] == "0.00"
                assert values["T1RXXXXG04"] == "0.00"
                assert values["T1RXXXXG5A"] == "200.00"
                assert values["T1RXXXXG5"] == "0.00"
            else:
                assert len(values) == 4
        assert current.manifest["render"]["signed_reconciliation"]["levy_accrued"] == "0.00"
        assert old.status == current.status == "internal_review_only"


async def test_hire_order_is_bound_to_its_own_contract_and_month(artifact_engine):
    for filename in ("p13xmlmeta261212_internal_xml_metadata.py", "p13xmlsrc261212_retained_4df_source.py"):
        await _install_guard_migration(artifact_engine, filename)
    async with AsyncSession(artifact_engine, expire_on_commit=False) as db:
        case = await setup(db, paid=True, peer_hire=True)
        async with db.begin_nested() as trial:
            initial = await persist(db, case)
            cols = [c for c in Artifact.__table__.columns if c.name not in {"id", "created_at"}]
            original = dict((await db.execute(select(*cols).where(
                Artifact.id == initial["id"]))).mappings().one())
            await trial.rollback()
        for defect in ("unrelated", "date", "omitted"):
            bad = deepcopy(original)
            events = bad["source_snapshot"]["employment_events"]
            assert len(events) == 1 and events[0]["id"] == case.hire.id
            if defect == "unrelated":
                events[0]["employment_contract_id"] = case.contract.id
            elif defect == "date":
                events[0]["effective_date"] = "2026-09-02"
            else:
                events.clear()
            bad["source_sha256"] = bad["manifest"]["source_sha256"] = source_hash(bad["source_snapshot"])
            bad["artifact_sha256"] = source_hash(bad["manifest"])
            with pytest.raises(DBAPIError, match="employment source mismatch") as failure:
                async with db.begin_nested():
                    await db.execute(insert(Artifact.__table__).values(**bad))
            assert failure.value.orig.sqlstate == "23514"
        saved = await persist(db, case)
        await db.commit()
    async with AsyncSession(artifact_engine) as db:
        retained = await read_regulatory_artifact(db, company_id=case.company.id, artifact_id=saved["id"])
        body = ET.fromstring(retained.xml_bytes).find("DECLARBODY")
        assert body.findtext("T1RXXXXG06D") == "01092026"
        assert body.find("T1RXXXXG07D") is None
        assert retained.source_snapshot["employment_events"][0]["id"] == case.hire.id
        assert retained.manifest["emitted_packet"]["rows"][0]["provenance"]["native_employment_event_ids"] == [case.hire.id]

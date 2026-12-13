"""Supplemental 4DF review compared to a persisted salary reversal and synthetic documents."""
from copy import deepcopy
from datetime import date
import os
import xml.etree.ElementTree as ET

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from app.services.payroll_regulatory_4df_activities import (
    FormFieldError, review_retained_activities, verify_retained_activity_review,
)
from app.services.payroll_regulatory_artifact_service import read_regulatory_artifact
from test_payroll_regulatory_artifact_postgresql import (
    employee_engine, tax_engine, psp_engine, artifact_engine, setup, persist, report, request,
    reverse_payroll_disbursement_journal, _install_guard_migration,
)
from test_payroll_regulatory_4df_activities import facts, evidence, RECEIPT, digest
from test_payroll_regulatory_activity_return import reseal

pytestmark = [pytest.mark.asyncio, pytest.mark.skipif(
    os.environ.get("RUN_POSTGRES_E2E") != "1", reason="Disposable PostgreSQL required")]


async def test_supplemental_cells_are_bound_to_the_payment_reversal_and_documents(artifact_engine):
    for filename in ("p13xmlmeta261212_internal_xml_metadata.py", "p13xmlsrc261212_retained_4df_source.py"):
        await _install_guard_migration(artifact_engine, filename)
    async with AsyncSession(artifact_engine, expire_on_commit=False) as db:
        case = await setup(db, paid=True)
        company = case.company.id
        first = await persist(db, case)
        await db.commit()
        for payment in case.payments:
            await reverse_payroll_disbursement_journal(db, company_id=company,
                payroll_disbursement_id=payment.id, reversal_date=date(2026, 9, 30),
                reversed_by=case.creator.id)
        await db.commit()
        correction = await report(db, case)
        changed = await persist(db, case, report_id=correction.id,
            data=request(case, key="SYNTHETIC-activity-recheck", previous=first["id"],
                         document_type="correction"))
        await db.commit()
    async with AsyncSession(artifact_engine) as db:
        def scope(grant):
            return dict(company_id=company, artifact_id=changed["id"],
                current=evidence(facts(reference=changed["artifact_sha256"], grant=grant)),
                previous=evidence(facts(amount="39.00", reference=first["artifact_sha256"], grant=grant)),
                receipt=RECEIPT, receipt_sha256=digest(RECEIPT))
        args = scope(False)
        result = await review_retained_activities(db, **args)
        assert await verify_retained_activity_review(db, candidate=result, **args)
        expected = {}
        for pair in ("R0201", "R0202", "R0203", "R0204", "R0205", "R0206"):
            gross = "40.00" if pair[-1] in "135" else "39.00"
            expected.update({pair + "G03A": gross, pair + "G04A": "7.20", pair + "G04": "7.20",
                             pair + "G5A": "2.00", pair + "G5": "2.00"})
            if pair[-1] not in "12":
                expected[pair + "G03"] = gross
        assert len(expected) == 34 and result["projection"]["section_ii"] == expected
        body = ET.fromstring(result["xml"]).find("DECLARBODY")
        assert {c.tag: c.text for c in body if c.tag.startswith("R02")} == expected
        for tag in expected:
            forged = deepcopy(result)
            forged["projection"]["section_ii"][tag] = "0.01"
            reseal(forged["projection"])
            with pytest.raises(FormFieldError, match="documented sources"):
                await verify_retained_activity_review(db, candidate=forged, **args)
        forged = deepcopy(result)
        forged["xml"] = forged["xml"].replace(b">40.00<", b">41.00<", 1)
        with pytest.raises(FormFieldError, match="XML differs"):
            await verify_retained_activity_review(db, candidate=forged, **args)

        args = scope(True)
        grant = await review_retained_activities(db, **args)
        assert grant["xml"] is None and grant["official_generation"] == "BLOCKED"
        assert "NATIVE_GRANT_SECTION_I_IDENTITIES_TAXES_AND_PAYMENTS" in grant["unresolved_dependencies"]
        assert await verify_retained_activity_review(db, candidate=grant, **args)
        assert len(grant["projection"]["section_iii"]) == 2
        for index, (marker, amount) in enumerate((("1", "39.00"), ("0", "40.00"))):
            values = {"T3RXXXXG02S": "0012345678", "T3RXXXXG03S": "SYNTHETIC-001",
                      "T3RXXXXG04D": "01092026", "T3RXXXXG05D": "11102026",
                      "T3RXXXXG06S": "SYNTHETIC funding", "T3RXXXXG07D": "18092026",
                      "T3RXXXXG08A": "200.00", "T3RXXXXG08": amount, "T3RXXXXG09A": "25.00",
                      "T3RXXXXG09": "7.00", "T3RXXXXG10A": "5.00", "T3RXXXXG10": "3.00",
                      "T3RXXXXG11": marker}
            assert grant["projection"]["section_iii"][index] == dict(row_number=index + 1, cells=values)
            for tag in values:
                forged = deepcopy(grant)
                del forged["projection"]["section_iii"][index]["cells"][tag]
                reseal(forged["projection"])
                with pytest.raises(FormFieldError, match="documented sources"):
                    await verify_retained_activity_review(db, candidate=forged, **args)
        for data in (first, changed):
            artifact = await read_regulatory_artifact(db, company_id=company, artifact_id=data["id"])
            assert artifact.xml_sha256 == data["xml_sha256"]
            assert artifact.artifact_sha256 == data["artifact_sha256"]
            assert all(not c.tag.startswith(("R02", "T3R")) for c in ET.fromstring(artifact.xml_bytes)[1])
        assert not db.new and not db.dirty and not db.deleted

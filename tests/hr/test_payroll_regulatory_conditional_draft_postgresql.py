"""XSD v11, September 2026. Synthetic declarations, actual isolated ERP drafts.

No declaration in this test establishes an entitlement or a category mapping.
"""
from copy import deepcopy
from hashlib import sha256
import os
import xml.etree.ElementTree as ET

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.payroll_regulatory_report import PayrollRegulatoryReportRow
from app.services.payroll_regulatory_draft_preview import draft_preview, verify_draft_preview
from app.services.payroll_regulatory_form_fields import FormFieldError
from app.services.payroll_regulatory_report_service import create_payroll_regulatory_report
from test_payroll_regulatory_artifact_postgresql import employee_engine, tax_engine, psp_engine, artifact_engine, setup
from test_payroll_regulatory_form_fields import row


pytestmark = [pytest.mark.asyncio, pytest.mark.skipif(
    os.environ.get("RUN_POSTGRES_E2E") != "1", reason="Disposable PostgreSQL required")]


async def draft_case(db, kind, rows):
    case = await setup(db, paid=False)
    report = await create_payroll_regulatory_report(db, company_id=case.company.id,
        payroll_period_id=case.period.id, report_kind=kind, created_by=case.creator.id)
    await db.commit()
    declaration = dict(filing_date="2026-10-15", director_identity="0012345678",
        director_name="SYNTHETIC director", accountant_identity="0012345679", accountant_name="SYNTHETIC accountant")
    args = dict(company_id=case.company.id, report_id=report.id, kind=kind, declaration=declaration,
                rows=rows, tax_office_code="2601")
    return report, args


async def still_draft(db, report):
    await db.refresh(report)
    assert report.status == "draft" and report.generated_at is None and report.generated_by is None
    assert await db.scalar(select(PayrollRegulatoryReportRow.id).where(
        PayrollRegulatoryReportRow.payroll_regulatory_report_id == report.id)) is None
    assert not db.new and not db.dirty and not db.deleted


async def check_cells(db, args, expected, absent):
    candidate = await draft_preview(db, **args)
    assert candidate["structure_valid"] and candidate["official_generation"] == "BLOCKED"
    assert not candidate["regulator_accepted"] and not candidate["statutory_mapping_approved"]
    assert "INDEPENDENT_DECLARATION_AND_ROW_SOURCE_REVIEW" in candidate["unresolved_dependencies"]
    assert await verify_draft_preview(db, candidate=candidate, **args)
    body = ET.fromstring(candidate["xml"]).find("DECLARBODY")
    for number, tag, value in expected:
        element = tag if number is None else f"{tag}[@ROWNUM='{number}']"
        found, = body.findall(element)
        assert found.text == value
        changed = deepcopy(candidate)
        document = ET.fromstring(changed["xml"])
        body_copy = document.find("DECLARBODY")
        body_copy.remove(body_copy.find(element))
        changed["xml"] = ET.tostring(document, encoding="utf-8", xml_declaration=True)
        changed["document_sha256"] = sha256(changed["xml"]).hexdigest()
        with pytest.raises(FormFieldError, match="differs from its sources"):
            await verify_draft_preview(db, candidate=changed, **args)
    for number, tag in absent:
        element = tag if number is None else f"{tag}[@ROWNUM='{number}']"
        assert not body.findall(element)
    return candidate


async def test_d1_separate_income_days_minimum_and_special_service(artifact_engine):
    async with AsyncSession(artifact_engine, expire_on_commit=False) as db:
        # Distinct candidate rows. Codes are test inputs, pending dated Appendix 1 review.
        salary = dict(row("d1"), income_month=9, gross_accrued="4000.00", usc_base="4000.00",
                      usc_accrued="880.00", employment_days=30, unpaid_leave_days=2, special_service=1)
        sick = dict(row("d1"), income_month=9, insured_category="29", gross_accrued="1000.00",
                    usc_base="1000.00", usc_accrued="220.00", sick_days=3)
        difference = dict(row("d1"), income_month=9, minimum_base_difference="3647.00",
                          accrual_type=13, usc_accrued="802.34")
        del difference["gross_accrued"], difference["usc_base"]
        maternity = dict(row("d1"), income_month=9, insured_identity="0012345679",
                         insured_category="42", employment_days=30, maternity_days=30)
        rows = [salary, sick, difference, maternity]
        report, args = await draft_case(db, "d1", rows)
        expected = [(1, "T1RXXXXG6", "0"), (1, "T1RXXXXG8", "1"), (1, "T1RXXXXG13", "2"),
                    (1, "T1RXXXXG14", "30"), (1, "T1RXXXXG23", "1"),
                    (2, "T1RXXXXG8", "29"), (2, "T1RXXXXG12", "3"),
                    (3, "T1RXXXXG9", "13"), (3, "T1RXXXXG18", "3647.00"),
                    (4, "T1RXXXXG8", "42"), (4, "T1RXXXXG15", "30"),
                    (None, "R01G16", "15000.00"), (None, "R01G17", "15000.00"),
                    (None, "R01G18", "3647.00"), (None, "R01G20", "4102.34")]
        absent = [(1, "T1RXXXXG9"), (1, "T1RXXXXG12"), (1, "T1RXXXXG15"), (1, "T1RXXXXG18"),
                  (2, "T1RXXXXG14"), (3, "T1RXXXXG14"), (3, "T1RXXXXG16"), (3, "T1RXXXXG17"),
                  (4, "T1RXXXXG12"), (4, "T1RXXXXG13"), (None, "T1RXXXXG19"), (None, "R01G19"),
                  (None, "T1RXXXXG25")]
        result = await check_cells(db, args, expected, absent)
        assert {"D1_GENDER_ENCODING_OFFICIAL_CONFIRMATION", "DATED_DICTIONARY:insured_category",
                "D1_ACCRUAL_TYPE_APPLICATION"}.issubset(result["unresolved_dependencies"])
        for index, patch in [(0, dict(gender="X")), (0, dict(gender=None)), (0, dict(insured_category="00")),
                             (0, dict(special_service=2)), (0, dict(usc_withheld="10.00")),
                             (0, dict(unpaid_leave_days=31)), (0, dict(employment_days=31)),
                             (1, dict(sick_days=31)), (2, dict(accrual_type=16)),
                             (2, dict(minimum_base_difference="3647.001")), (3, dict(maternity_days=31))]:
            bad = deepcopy(rows)
            bad[index].update(patch)
            with pytest.raises(FormFieldError):
                await draft_preview(db, **dict(args, rows=bad))
        await still_draft(db, report)


async def test_d5_civil_contract_declaration(artifact_engine):
    async with AsyncSession(artifact_engine, expire_on_commit=False) as db:
        civil = dict(person_category=3, event_start="2026-09-11", event_document="SYNTHETIC civil contract",
                     citizenship=1, first_name="Тест", insured_identity="0012345678",
                     civil_contract_with_employee=1, transfer=0)
        report, args = await draft_case(db, "d5", [civil])
        await check_cells(db, args, [(1, "T1RXXXXG6", "1"), (1, "T1RXXXXG7", "3")],
                          [(None, "T1RXXXXG11"), (None, "T1RXXXXG19S"), (None, "T1RXXXXG20")])
        other = dict(civil, civil_contract_with_employee=0)
        await check_cells(db, dict(args, rows=[other]), [(1, "T1RXXXXG6", "0")], [(None, "T1RXXXXG11")])
        for bad in (dict(civil, civil_contract_with_employee=2), dict(civil, internal_secondary=1),
                    dict(civil, military_rank="SYNTHETIC"),
                    dict(row("d5"), civil_contract_with_employee=0, event_start="2026-09-11")):
            with pytest.raises(FormFieldError):
                await draft_preview(db, **dict(args, rows=[bad]))
        await still_draft(db, report)

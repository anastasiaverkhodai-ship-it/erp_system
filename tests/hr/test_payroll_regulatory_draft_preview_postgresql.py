"""Original documents only. Synthetic row inputs are not audited payroll evidence."""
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


@pytest.mark.parametrize("kind", ["d1", "d5", "d6"])
async def test_original_draft_physical_header_and_totals(artifact_engine, kind):
    async with AsyncSession(artifact_engine, expire_on_commit=False) as db:
        case = await setup(db, paid=False)
        report = await create_payroll_regulatory_report(db, company_id=case.company.id,
            payroll_period_id=case.period.id, report_kind=kind, created_by=case.creator.id)
        await db.commit()
        declaration = dict(filing_date="2026-10-15",
            director_identity="0012345678", director_name="SYNTHETIC director",
            accountant_identity="0012345679", accountant_name="SYNTHETIC accountant")
        fields = dict(HZ="1", HZY="2026", HZM="9", HNAME=case.company.name, HTIN="98765432",
            HFILL="15102026", HKBOS="0012345678", HBOS="SYNTHETIC director",
            HKBUH="0012345679", HBUH="SYNTHETIC accountant")
        absent = {"HZN", "HZU", "HTIN1"}
        if kind in {"d1", "d5"}:
            declaration.update(agreement_date="2026-06-11", agreement_number="120", branch_code="12")
            fields.update(HDDGV="11062026", HNDGV="120", HFIL="12")
        values = row(kind)
        if kind == "d1":
            values.update(income_month=9, gross_accrued="4000.00", usc_base="4000.00",
                          minimum_base_difference="4647.00", usc_accrued="1902.34")
            fields.update(R01G16="4000.00", R01G17="4000.00", R01G18="4647.00", R01G20="1902.34")
            absent.add("R01G19")
        elif kind == "d5":
            values.update(event_start="2026-09-01", event_document="SYNTHETIC order 01.09.2026")
        else:
            values.update(end_day=30)
        args = dict(company_id=case.company.id, report_id=report.id, kind=kind, declaration=declaration,
                    rows=[values], tax_office_code="2601")
        result = await draft_preview(db, **args)
        assert not result["statutory_mapping_approved"] and result["official_generation"] == "BLOCKED"
        assert result["structure_valid"] and "ERP_SOURCE_BINDING" in result["unresolved_dependencies"]
        assert await verify_draft_preview(db, candidate=result, **args)
        body = ET.fromstring(result["xml"]).find("DECLARBODY")
        assert {c.tag: c.text for c in body if "ROWNUM" not in c.attrib} == fields
        assert set(fields).isdisjoint(absent)
        assert len(fields) + len(absent) == {"d1": 21, "d5": 16, "d6": 13}[kind]
        for tag in (*fields, *sorted(absent)):
            changed = deepcopy(result)
            xml = ET.fromstring(changed["xml"])
            target = xml.find("DECLARBODY")
            if tag in fields:
                target.remove(target.find(tag))
            else:
                ET.SubElement(target, tag).text = "1"
            changed["xml"] = ET.tostring(xml, encoding="utf-8", xml_declaration=True)
            changed["document_sha256"] = sha256(changed["xml"]).hexdigest()
            with pytest.raises(FormFieldError, match="differs from its sources"):
                await verify_draft_preview(db, candidate=changed, **args)
        for override in (dict(company_id=case.company.id + 100000), dict(kind="d1" if kind != "d1" else "d5"),
                         dict(declaration=dict(declaration, company_tax_number="98765432")),
                         dict(declaration=dict(declaration, predecessor_tax_number="12345678")),
                         dict(declaration=dict(declaration, filing_date="2026-09-29"))):
            with pytest.raises(FormFieldError):
                await draft_preview(db, **dict(args, **override))
        await db.refresh(report)
        assert report.status == "draft" and report.generated_at is None and report.generated_by is None
        assert await db.scalar(select(PayrollRegulatoryReportRow.id).where(
            PayrollRegulatoryReportRow.payroll_regulatory_report_id == report.id)) is None
        assert not db.new and not db.dirty and not db.deleted

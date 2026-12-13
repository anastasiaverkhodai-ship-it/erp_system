"""XSD v11 draft replacements. All archive records are synthetic test inputs."""
from copy import deepcopy
from hashlib import sha256
import os
import xml.etree.ElementTree as ET

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from app.services.payroll_regulatory_draft_replacement import draft_replacement_preview, verify_draft_replacement
from app.services.payroll_regulatory_form_document import build_original_form_preview
from app.services.payroll_regulatory_form_fields import FormFieldError
from test_payroll_regulatory_artifact_postgresql import employee_engine, tax_engine, psp_engine, artifact_engine
from test_payroll_regulatory_conditional_draft_postgresql import draft_case, still_draft
from test_payroll_regulatory_form_fields import row


pytestmark = [pytest.mark.asyncio, pytest.mark.skipif(
    os.environ.get("RUN_POSTGRES_E2E") != "1", reason="Disposable PostgreSQL required")]


def evidence(label, **fields):
    content = b"SYNTHETIC ISOLATED TEST ONLY " + label.encode()
    return dict(reference="SYNTHETIC-" + label, content=content, sha256=sha256(content).hexdigest(), **fields)


def comparison(kind, mode, args):
    new = mode == "new"
    prior = deepcopy(args["rows"])
    prior[1]["first_name"] = "Помилка"
    original = dict(reporting_month="2026-09", rows=prior, tax_office_code="2601", document_number=1,
        header=dict(args["declaration"], company_tax_number="12345678" if mode == "successor" else "98765432",
                    company_name="SYNTHETIC original", filing_date="2026-10-12"))
    previous = build_original_form_preview(kind, **original)
    receipt = evidence("receipt", document_sha256=previous["document_sha256"], received_on="2026-10-13")
    deadline = evidence("deadline", reporting_month="2026-09", due_on="2026-10-20")
    succession = evidence("succession", predecessor_tax_number="12345678", successor_tax_number="98765432",
                          effective_on="2026-10-22") if mode == "successor" else None
    return dict(args, report_type="new" if new else "correction", original=original,
                declaration=dict(args["declaration"], filing_date="2026-10-20" if new else "2026-10-23"),
                receipt=receipt, deadline=deadline, succession=succession)


def inputs(kind):
    current = row(kind)
    if kind == "d1":
        current.update(income_month=9, employment_days=30)
    elif kind == "d5":
        current.update(event_start="2026-09-11", event_document="SYNTHETIC order 11.09.2026")
    else:
        current.update(end_day=30)
    return [dict(current, insured_identity="0012345679", first_name="Інша"), current]


@pytest.mark.parametrize("kind", ["d1", "d5", "d6"])
@pytest.mark.parametrize("mode", ["new", "correction", "successor"])
async def test_exact_row_pair_and_conditional_header(artifact_engine, kind, mode):
    async with AsyncSession(artifact_engine, expire_on_commit=False) as db:
        report, args = await draft_case(db, kind, inputs(kind))
        request = comparison(kind, mode, args)
        before = deepcopy(request)
        result = await draft_replacement_preview(db, **request)
        assert request == before and result["original_positions"] == [2] and result["row_count"] == 2
        assert result["source_proof"]["original_sha256"] == request["receipt"]["document_sha256"]
        assert result["structure_valid"] and result["official_generation"] == "BLOCKED"
        assert not result["statutory_mapping_approved"] and not result["regulator_accepted"]
        assert "AUTHENTIC_ACCEPTED_REPORT_ROW_LINEAGE" in result["unresolved_dependencies"]
        assert await verify_draft_replacement(db, candidate=result, **request)
        root = ET.fromstring(result["xml"])
        body = root.find("DECLARBODY")
        new = mode == "new"
        assert root.findtext("DECLARHEAD/C_DOC_STAN") == ("2" if new else "3")
        expected = {"HZN" if new else "HZU": "1", "HZY": "2026", "HZM": "9",
                    "HTIN": "98765432", "HFILL": "20102026" if new else "23102026",
                    "HKBOS": "0012345678", "HKBUH": "0012345679"}
        if mode == "successor":
            expected["HTIN1"] = "12345678"
            assert "INDEPENDENT_SUCCESSION_DOCUMENT_REVIEW" in result["unresolved_dependencies"]
        for tag in ("HZ", "HZN", "HZU", "HTIN1"):
            assert [v.text for v in body.findall(tag)] == ([expected[tag]] if tag in expected else [])
        assert all(body.findtext(key) == value for key, value in expected.items())
        marker = {"d1": "T1RXXXXG25", "d5": "T1RXXXXG20", "d6": "T1RXXXXG17"}[kind]
        name = {"d1": "T1RXXXXG112S", "d5": "T1RXXXXG92S", "d6": "T1RXXXXG82S"}[kind]
        assert [(v.get("ROWNUM"), v.text) for v in body.findall(marker)] == [("1", "1"), ("2", "0")]
        assert [v.text for v in body.findall(name)] == ["Помилка", "Тест"]
        assert {v.get("ROWNUM") for v in body if "ROWNUM" in v.attrib} == {"1", "2"}
        if kind == "d1":
            assert result["signed_reconciliation"] == dict(gross_accrued="0.00", usc_base="0.00", usc_accrued="0.00")
            assert result["physical_totals"] == dict(R01G16="20000.00", R01G17="20000.00", R01G20="4400.00")
            assert body.findtext("R01G20") == "4400.00" and body.find("R01G19") is None
        else:
            assert result["signed_reconciliation"] == result["physical_totals"] == {}
        for tag in ("HZN", "HZU", "HTIN1", marker + "[@ROWNUM='1']", marker + "[@ROWNUM='2']",
                    name + "[@ROWNUM='1']", "HBOS"):
            edited = deepcopy(result)
            xml = ET.fromstring(edited["xml"])
            copy_body = xml.find("DECLARBODY")
            target = copy_body.find(tag)
            if target is None:
                ET.SubElement(copy_body, tag).text = "1"
            else:
                copy_body.remove(target)
            edited["xml"] = ET.tostring(xml, encoding="utf-8", xml_declaration=True)
            edited["document_sha256"] = sha256(edited["xml"]).hexdigest()
            with pytest.raises(FormFieldError, match="differs"):
                await verify_draft_replacement(db, candidate=edited, **request)
        if mode == "successor":
            for patch in (None, dict(request["succession"], successor_tax_number="00000001"),
                          dict(request["succession"], effective_on="2026-11-01"),
                          dict(request["succession"], content=b"changed"),
                          dict(request["succession"], predecessor_tax_number="00000002")):
                with pytest.raises(FormFieldError):
                    await draft_replacement_preview(db, **dict(request, succession=patch))
        for bad in (dict(receipt=None), dict(receipt=dict(request["receipt"], document_sha256="0" * 64)),
                    dict(receipt=dict(request["receipt"], received_on="2026-10-11")),
                    dict(deadline=dict(request["deadline"], reporting_month="2026-10")),
                    dict(report_type="correction" if new else "new"),
                    dict(company_id=args["company_id"] + 100000)):
            with pytest.raises(FormFieldError):
                await draft_replacement_preview(db, **dict(request, **bad))
        await still_draft(db, report)


async def test_d1_deadline_and_signed_change(artifact_engine):
    async with AsyncSession(artifact_engine, expire_on_commit=False) as db:
        report, args = await draft_case(db, "d1", inputs("d1"))
        request = comparison("d1", "new", args)
        original = request["original"]
        # Keep the error monetary only, with unchanged non-monetary particulars.
        original["rows"][1]["first_name"] = "Тест"
        request["receipt"]["document_sha256"] = build_original_form_preview("d1", **original)["document_sha256"]
        for rows in (original["rows"], original["rows"][::-1], original["rows"][:1],
                     [original["rows"][0], original["rows"][0]],
                     [original["rows"][0], dict(original["rows"][1], correction_marker=1)]):
            with pytest.raises(FormFieldError):
                await draft_replacement_preview(db, **dict(request, rows=rows))
        request["rows"][1].update(gross_accrued="9000.00", usc_base="9000.00", usc_accrued="1980.00")
        result = await draft_replacement_preview(db, **request)
        assert result["physical_totals"] == dict(R01G16="19000.00", R01G17="19000.00", R01G20="4180.00")
        assert result["signed_reconciliation"] == dict(gross_accrued="-1000.00", usc_base="-1000.00", usc_accrued="-220.00")
        request.update(report_type="correction", declaration=dict(request["declaration"], filing_date="2026-10-21"))
        with pytest.raises(FormFieldError, match="separate type 2/3"):
            await draft_replacement_preview(db, **request)
        await still_draft(db, report)

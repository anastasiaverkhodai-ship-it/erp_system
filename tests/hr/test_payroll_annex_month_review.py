"""Offline financial comparisons. All supplied data is synthetic."""
import xml.etree.ElementTree as ET

import pytest

from app.services.payroll_annex_month_review import MonthReview, _gross
from app.services.payroll_regulatory_form_document import build_original_form_preview
from test_payroll_regulatory_form_fields import row


def _body(*rows):
    document = build_original_form_preview("d1", reporting_month="2026-09", rows=rows,
        header=dict(filing_date="2026-10-19", director_identity="0012345678", director_name="Synthetic",
                    company_tax_number="12345678", company_name="Synthetic"), tax_office_code="2601")
    return ET.fromstring(document["xml"]).find("DECLARBODY")


def _d1(identity, amount="100.00", **extra):
    return dict(row("d1"), insured_identity=identity, income_month=9, gross_accrued=amount,
                usc_base=amount, usc_accrued="22.00", **extra)


def _financial(identity, amount="100.00"):
    return dict(role="financial", values=dict(taxpayer_identity=identity, gross_accrued=amount, income_code="101"))


def test_separate_contracts_one_person_and_second_relief_do_not_duplicate_income():
    body = _body(_d1("0012345678"), _d1("0012345678", "200.00", employment_days=9))
    second = dict(role="additional_relief_candidate", values=dict(taxpayer_identity="0012345678", tax_relief_code="04"))
    result = _gross(body, [_financial("0012345678", "300.00"), second], "2026-09")
    assert result == dict(status="GROSS_MATCH", persons_compared=1, unmatched_identities=0, different_amounts=0)
    second["values"]["gross_accrued"] = "0.01"
    with pytest.raises(ValueError):
        _gross(body, [_financial("0012345678", "300.00"), second], "2026-09")


def test_same_total_cannot_hide_cross_employee_differences():
    body = _body(_d1("0012345678"), _d1("0012345679"))
    financial = [_financial("0012345678", "99.99"), _financial("0012345679", "100.01")]
    result = _gross(body, financial, "2026-09")
    assert result["status"] == "GROSS_DIFFERS" and result["different_amounts"] == 2
    assert _gross(body, financial, "2026-10") == dict(status="ALLOCATION_REVIEW")
    assert _gross(None, financial, "2026-09") == dict(status="NOT_COMPARED")
    body.find("R01G16").text = "200.01"
    with pytest.raises(ValueError):
        _gross(body, financial, "2026-09")


@pytest.mark.parametrize("changes", [dict(d1_report_id=True), dict(d5_source_id=-1), dict(d1_correction_id=0),
                                      dict(company_id=8), dict(month="2026-20"), dict(gross="100.00")])
def test_month_review_only_accepts_month_and_typed_source_selection(changes):
    with pytest.raises(ValueError):
        MonthReview.model_validate(dict({"month": "2026-09"}, **changes))

"""Source coverage and request boundaries of the native-only path."""
from copy import deepcopy

from pydantic import ValidationError
import pytest

from app.schemas.payroll_annex_archive import NativePreview, NativeScope, NativeSave
from app.services.payroll_annex_native import _assemble, _requirements
from app.services.payroll_annex_retention import _source_digest, request_digest
from app.services.payroll_regulatory_form_fields import FormFieldError


def example():
    row = dict(values=dict(gross_accrued="75.00", usc_base="75.00", usc_accrued="16.50"),
               missing_required_fields=["insured_category", "special_service"],
               unresolved_dependencies=["D1_GENDER_ENCODING_OFFICIAL_CONFIRMATION"],
               source_proof=dict(payroll_calculation_id=76))
    scope = dict(company_id=8, period_id=1, report_id=2, revision=2, reporting_month="2026-09", kind="d1")
    controls = dict(native_gross_total="75.00", native_usc_total="16.50",
                    calculations_without_monetary_candidate=[],
                    native_coverage=dict(source_integrity="PASS", missing_source_line_ids=[],
                                         calculation_count=1, employer_contribution_total="16.50"))
    witness = dict(report_id=1, comparison_sha256="b" * 64, current_personnel_packets=[dict(controls=controls)])
    return scope, row, controls, witness


def data(info):
    return dict(personnel_report_id=1, comparison_sha256=info["comparison_sha256"],
                tax_office_code="2601", declaration={"filing_date": "2026-10-12"},
                supplements=[dict(row_no=1, row_sha256=info["rows"][0]["row_sha256"],
                                  insured_category="1", special_service=0)])


@pytest.mark.parametrize("field", ["gross_accrued", "usc_base", "usc_accrued", "allocation"])
def test_optional_money_cells_must_have_payroll_sources(field):
    scope, row, controls, witness = example()
    if field == "allocation":
        controls["calculations_without_monetary_candidate"] = [76]
    else:
        del row["values"][field]
    info = _requirements(scope, witness, [row])
    assert "D1_PAYROLL_ALLOCATION_REQUIRED" in info["source_blockers"]
    with pytest.raises(FormFieldError):
        _assemble(info, [row], NativePreview(**data(info)))


@pytest.mark.parametrize("field", [
    "gross_accrued", "usc_base", "usc_accrued", "native_gross_total", "native_usc_total",
    "employer_contribution_total", "calculation_count", "missing_source_line_ids", "source_integrity",
])
def test_one_cent_or_incomplete_ledger_cannot_be_ignored(field):
    scope, row, controls, witness = example()
    if field in row["values"]:
        row["values"][field] = "16.51" if field == "usc_accrued" else "75.01"
    elif field in controls:
        controls[field] = "16.51" if field == "native_usc_total" else "75.01"
    else:
        controls["native_coverage"][field] = dict(calculation_count=2, missing_source_line_ids=[4],
                                                 source_integrity="FAIL").get(field, "16.51")
    with pytest.raises(FormFieldError):
        _requirements(scope, witness, [row])


@pytest.mark.parametrize("extra", [
    {"rows": []}, {"sources": []}, {"kind": "d6"}, {"company_id": 8}, {"report_id": 1},
    {"actor_id": 1}, {"report_type": "new"}, {"document_number": True}, {"tax_office_code": 2601},
    {"comparison_sha256": "a" * 63}, {"correction_snapshot_id": 0}, {"personnel_report_id": True},
])
def test_cannot_send_manual_context_to_native_route(extra):
    scope, row, _, witness = example()
    command = data(_requirements(scope, witness, [row]))
    with pytest.raises(ValidationError):
        NativePreview(**dict(command, **extra))


@pytest.mark.parametrize("extra", [
    {"special_service": False}, {"special_service": 2}, {"insured_category": "0"},
    {"insured_category": 1}, {"insured_category": "001"}, {"gross_accrued": "10.10"},
    {"row_no": 0}, {"row_sha256": None}, {"special_service_code": "UNSIGNED"},
])
def test_only_typed_missing_d1_fields_are_declarable(extra):
    scope, row, _, witness = example()
    command = data(_requirements(scope, witness, [row]))
    command["supplements"][0].update(extra)
    with pytest.raises(ValidationError):
        NativePreview(**command)


def test_no_overwriting_known_cells_and_no_personal_data_in_requirements():
    scope, row, _, witness = example()
    row["values"]["first_name"] = "Example"
    original = deepcopy(row)
    info = _requirements(scope, witness, [row])
    item, = info["rows"]
    assert set(item) == {"row_no", "row_sha256", "missing_fields", "payroll_calculation_id"}
    assert "Example" not in repr(info) and "75.00" not in repr(info)
    args = NativePreview(**data(info))
    sources = _assemble(info, [row], args)
    assert row == original and sources["rows"][0]["first_name"] == "Example"
    row["values"]["special_service"] = 1
    with pytest.raises(FormFieldError):
        _assemble(info, [row], args)
    assert "D1_PERSONNEL_SOURCE_REQUIRED" in _requirements(scope, witness, [row])["source_blockers"]


def test_binding_distinguishes_same_values_from_another_source_or_a_manual_draft():
    scope, row, _, witness = example()
    info = _requirements(scope, witness, [row])
    command = data(info)
    NativeScope(personnel_report_id=1)
    args = NativeSave(**command, request_key="one-read", expected_archive_sha256="e" * 64)
    sources = _assemble(info, [row], args)
    manual = _source_digest(sources, None)
    assert manual == request_digest(sources)
    assert len({manual, _source_digest(sources, "a" * 64), _source_digest(sources, "b" * 64)}) == 3
    with pytest.raises(FormFieldError):
        _source_digest(sources, "short")
    for changed in (dict(witness, comparison_sha256="a" * 64), dict(witness)):
        current = _requirements(scope if changed != witness else dict(scope, report_id=9), changed, [row])
        with pytest.raises(FormFieldError):
            _assemble(current, [row], args)


def test_no_d5_dates_and_no_d6_basis_return_actionable_gaps_only():
    scope, row, controls, witness = example()
    row.update(missing_required_fields=[], values={}, checks="PARTIAL_CELLS_ONLY")
    controls["source_coverage"] = "COMPLETE"
    for kind, reason in (("d5", "D5_EVENT_DATE_REQUIRED"), ("d6", "D6_DOCUMENTED_INTERVAL_REQUIRED")):
        info = _requirements(dict(scope, kind=kind), witness, [row])
        assert info["source_blockers"] == [reason]
        with pytest.raises(FormFieldError):
            _assemble(info, [row], NativePreview(**dict(data(info), supplements=[])))
        with pytest.raises(FormFieldError):
            _requirements(dict(scope, kind=kind), witness, [])

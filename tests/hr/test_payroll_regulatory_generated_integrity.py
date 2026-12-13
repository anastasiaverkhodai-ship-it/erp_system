"""Statutory generated-row integrity contracts."""
import json
from types import SimpleNamespace as NS

import pytest

from app.services.payroll_regulatory_generated_integrity import (
    validate_mapped_report_rows,
    RegulatoryGeneratedIntegrityError,
)


def sample(kind="d1", code="D1_VERIFIED"):
    payload = {
        "company_id": 1,
        "payroll_period_id": 12,
        "report_kind": kind,
        "normative_mapping_id": 17,
        "source_id": 91,
        "source_sha256": "a" * 64,
    }
    return NS(
        company_id=1,
        row_no=1,
        row_code=code,
        payload_json=json.dumps(payload),
    )


def verify(rows, kind="d1", approvals=frozenset({17})):
    return validate_mapped_report_rows(
        report_kind=kind,
        company_id=1,
        period_id=12,
        rows=rows,
        approved_mapping_ids=approvals,
    )


def test_verified_row_structure():
    assert len(verify([sample()])) == 1


def test_internal_snapshot_is_not_statutory_report():
    with pytest.raises(
        RegulatoryGeneratedIntegrityError,
        match="Internal source evidence",
    ):
        verify([sample(code="SOURCE_EVIDENCE_V1")])


def test_missing_mapping_approval():
    with pytest.raises(
        RegulatoryGeneratedIntegrityError,
        match="independently approved",
    ):
        verify([sample()], approvals=frozenset())


def test_wrong_company():
    row = sample()
    row.company_id = 2
    with pytest.raises(
        RegulatoryGeneratedIntegrityError,
        match="Cross-company",
    ):
        verify([row])


def test_wrong_form():
    with pytest.raises(RegulatoryGeneratedIntegrityError):
        verify([sample()], kind="4df")


def test_duplicate_source():
    rows = [sample(), sample()]
    rows[1].row_no = 2
    with pytest.raises(
        RegulatoryGeneratedIntegrityError,
        match="Duplicate",
    ):
        verify(rows)


def test_missing_source_fingerprint():
    row = sample()
    payload = json.loads(row.payload_json)
    payload["source_sha256"] = ""
    row.payload_json = json.dumps(payload)
    with pytest.raises(
        RegulatoryGeneratedIntegrityError,
        match="fingerprint",
    ):
        verify([row])


def _slice(position, *, part=1, total=1):
    row = sample("4df", "4DF_VERIFIED")
    row.row_no = position
    payload = json.loads(row.payload_json)
    payload.update(slice_number=part, slice_count=total)
    row.payload_json = json.dumps(payload)
    return row


@pytest.mark.parametrize("suffix", [
    '"company_id":1', '"detail":{"paid":10,"paid":0}', '"amount":NaN',
    '"amount":Infinity', '"amount":1e99999', '"slice_number":null',
])
def test_ambiguous_values_never_reach_the_mapping_gate(suffix):
    row = sample()
    row.payload_json = row.payload_json[:-1] + "," + suffix + "}"
    with pytest.raises(RegulatoryGeneratedIntegrityError):
        verify([row])


@pytest.mark.parametrize("field,value", [
    ("company_id", True), ("payroll_period_id", 12.0),
    ("source_id", False), ("normative_mapping_id", 17.0),
])
def test_exact_integer_scope(field, value):
    row = sample()
    row.payload_json = json.dumps(dict(json.loads(row.payload_json), **{field: value}))
    with pytest.raises(RegulatoryGeneratedIntegrityError):
        verify([row])


@pytest.mark.parametrize("first", [True, False])
def test_same_income_cannot_be_submitted_both_whole_and_in_parts(first):
    whole = sample("4df", "4DF_VERIFIED")
    whole.row_no = 1 if first else 2
    part = _slice(3 - whole.row_no)
    with pytest.raises(RegulatoryGeneratedIntegrityError, match="Duplicate"):
        verify([whole, part] if first else [part, whole], "4df")


def test_slices_require_one_source_fingerprint_and_complete_membership():
    rows = [_slice(1, total=2), _slice(2, part=2, total=2)]
    def check(ids):
        return validate_mapped_report_rows(report_kind="4df", company_id=1, period_id=12,
            approved_mapping_ids={17}, rows=rows, expected_source_ids=ids)
    assert len(check([91])) == 2
    for ids in ([], [91, 91], [91, 92], [92], [91.0]):
        with pytest.raises(RegulatoryGeneratedIntegrityError, match="inventory"):
            check(ids)
    rows[1].payload_json = rows[1].payload_json.replace("a" * 64, "b" * 64)
    with pytest.raises(RegulatoryGeneratedIntegrityError, match="fingerprint"):
        check([91])


def test_large_incomplete_slice_count_is_rejected_without_range_allocation():
    with pytest.raises(RegulatoryGeneratedIntegrityError, match="Incomplete"):
        verify([_slice(1, total=10**30)], "4df")

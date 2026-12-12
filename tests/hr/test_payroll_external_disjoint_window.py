"""A documented local exclusion can precede another job's whole reference period."""
from copy import deepcopy
from datetime import date
from decimal import Decimal as D

import pytest

from app.schemas.payroll_external_insurance_evidence import ExternalInsuranceEvidence
from app.services.payroll_external_insurance_service import external_monthly_basis
from app.services.payroll_sick_leave_service import PayrollSickLeaveDerivationError
from test_payroll_external_first_day_window import certificate_window
from test_payroll_external_replacement_proof import first_day, other_job


def excluded_window():
    return dict(first_day(), basis_method='documented_no_earnings_monthly_salary',
                reference_period_start=date(2025, 9, 1), reference_period_end=date(2026, 8, 31))


@pytest.mark.parametrize('another_job', [False, True])
def test_local_exclusion_cannot_hide_unproved_external_days(another_job):
    packet = certificate_window(1, 'short_gap')
    if another_job:
        second = packet['certificates'][0]
        second.update(employer_identifier='SYNTHETIC-SECOND', employment_kind='secondary')
        second['case_month'].update(employer_identifier='SYNTHETIC-SECOND', contract_reference='SYNTHETIC JOB B')
        packet = other_job()
        packet['certificates'].append(second)
        packet['declared_other_employer_identifiers'].append(second['employer_identifier'])
    evidence = ExternalInsuranceEvidence.model_validate(packet)
    before = deepcopy(evidence)
    basis = excluded_window()
    with pytest.raises(PayrollSickLeaveDerivationError, match='own reference period'):
        external_monthly_basis(basis, evidence)
    assert evidence == before and basis == excluded_window()


def test_disjoint_job_requires_only_its_actual_window():
    evidence = ExternalInsuranceEvidence.model_validate(certificate_window(1, 'short'))
    before = deepcopy(evidence)
    row = external_monthly_basis(excluded_window(), evidence)[0]
    assert D(row['own_daily_average']) == 1000 and D(row['other_job_daily_averages']) == 500
    proof = row['monthly_source_proof']
    month, = proof['actual_months']
    assert month['month'] == '2026-09-01' and D(month['observed_total']) == 7500
    assert month['observed'][0]['covered_through'] == '2026-09-27'
    assert proof['normative_allocation'] == 'PENDING_NORMATIVE_DECISION'
    assert evidence == before

"""Synthetic external payroll. Local day one and an independent external window."""
from copy import deepcopy
from decimal import Decimal as D

import pytest

from app.schemas.payroll_external_insurance_evidence import ExternalInsuranceEvidence
from app.services.payroll_external_insurance_service import external_monthly_basis
from app.services.payroll_sick_leave_service import PayrollSickLeaveDerivationError
from test_payroll_external_replacement_proof import first_day, other_job


def certificate_window(contract_id, case):
    packet = other_job(contract_id)
    c = packet['certificates'][0]
    if case == 'missing':
        c['months'].pop(7)
    elif case == 'stale':
        c['months'][0].update(month='2025-08-01')
    elif case == 'truncated':
        c['months'][0].update(covered_through='2025-09-29')
    elif case == 'one_completed':
        c.update(employed_from='2026-07-12', months=[
            dict(month='2026-08-01', contribution_bearing_earnings='15500.00')])
    elif case in ('short', 'short_gap', 'cross', 'cross_gap'):
        c.update(employed_from='2026-09-13', months=[
            dict(month='2026-09-01', covered_through='2026-09-27', contribution_bearing_earnings='7500.00')])
        if case == 'short_gap':
            c['months'][0]['covered_through'] = '2026-09-26'
        elif case.startswith('cross'):
            c.update(employed_from='2026-08-30')
            c['months'][0]['contribution_bearing_earnings'] = '13500.00'
            if case == 'cross':
                c['months'].insert(0, dict(month='2026-08-01', contribution_bearing_earnings='1000.00'))
    else:
        raise AssertionError(case)
    return packet


@pytest.mark.parametrize('case', ['missing', 'stale', 'truncated', 'short_gap', 'cross_gap'])
def test_local_first_day_cannot_erase_an_existing_external_reference(case):
    packet = ExternalInsuranceEvidence.model_validate(certificate_window(1, case))
    basis = first_day()
    with pytest.raises(PayrollSickLeaveDerivationError, match='own reference period'):
        external_monthly_basis(basis, packet)
    assert basis == first_day()


@pytest.mark.parametrize('case,expected', [
    ('one_completed', ['2026-08-01']), ('short', ['2026-09-01']), ('cross', ['2026-08-01', '2026-09-01']),
])
def test_documented_shorter_period_never_requires_invented_months(case, expected):
    packet = ExternalInsuranceEvidence.model_validate(certificate_window(1, case))
    original = deepcopy(packet)
    result = external_monthly_basis(first_day(), packet)[0]
    assert [row['month'] for row in result['monthly_source_proof']['actual_months']] == expected
    assert D(result['own_daily_average']) == 1000 and D(result['other_job_daily_averages']) == 500
    assert packet == original


def test_each_employer_must_prove_its_own_months():
    packet = other_job()
    c = certificate_window(1, 'cross_gap')['certificates'][0]
    c.update(employer_identifier='SYNTHETIC-SECOND', employment_kind='secondary')
    c['case_month'].update(employer_identifier='SYNTHETIC-SECOND', contract_reference='SYNTHETIC JOB B')
    packet['certificates'].append(c)
    packet['declared_other_employer_identifiers'].append(c['employer_identifier'])
    with pytest.raises(PayrollSickLeaveDerivationError, match='own reference period'):
        external_monthly_basis(first_day(), ExternalInsuranceEvidence.model_validate(packet))

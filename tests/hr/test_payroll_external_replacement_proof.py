"""Synthetic documents only. No official rule approval is implied."""
from copy import deepcopy
from datetime import date
from decimal import Decimal as D
import pytest
from pydantic import ValidationError

from test_payroll_external_insurance import external_payload
from app.schemas.payroll_external_insurance_evidence import ExternalInsuranceEvidence
from app.schemas.payroll_insurance_evidence import InsuranceEvidenceCreate
from app.services.payroll_external_insurance_service import external_monthly_basis
from app.services.payroll_sick_leave_service import PayrollSickLeaveDerivationError
from app.services.payroll_sick_replacement_limits import require_january_reference_invariance


def other_job(contract_id=1, *, empty=False):
    packet = external_payload(contract_id)
    c = packet['certificates'][0]
    c.update(case_average_daily='500.00', case_average_document=dict(
        c['document'], reference='SYNTHETIC average calculation', sha256='d' * 64))
    if empty:
        c.update(employed_from=packet['case_start'], months=[])
    c['case_month'] = dict(employer_identifier=c['employer_identifier'], contract_reference='SYNTHETIC JOB A',
        insured_tax_number=c['insured_tax_number'], medical_case_reference=packet['medical_case_reference'],
        month='2026-09-01', as_of=packet['case_start'], amount_kind='contractual_salary' if empty else 'accrued_salary',
        amount='15220.00' if empty else '12789.12', currency='UAH', received_on=packet['case_start'],
        document=dict(c['document'], reference='SYNTHETIC case-month statement', sha256='a' * 64),
        archive_reference='SYNTHETIC archive A', verification_reference='SYNTHETIC documentary verification A')
    return packet


def first_day():
    return dict(basis_method='first_day_monthly_salary', reference_period_start=None,
        reference_period_end=None, limit_reference_end=date(2026, 8, 31),
        eligible_earnings=D('30440.00'), eligible_days=D('30.44'))


def test_pre_extension_serialization_and_case_information_are_distinct():
    before = external_payload()
    old = ExternalInsuranceEvidence.model_validate(before).model_dump(mode='json')
    assert all('case_month' not in cert for cert in old['certificates'])
    assert ExternalInsuranceEvidence.model_validate(old).model_dump(mode='json') == old
    packet = other_job()
    c = packet['certificates'][0]
    c['case_month']['amount_kind'] = 'unclassified'
    original = first_day()
    result = external_monthly_basis(original, ExternalInsuranceEvidence.model_validate(packet))[0]
    proof = result['monthly_source_proof']
    assert proof['case_month_information'][0]['amount_kind'] == 'unclassified'
    assert proof['normative_allocation'] == 'PENDING_NORMATIVE_DECISION'
    assert len(proof['actual_months']) == 12
    assert all(D(row['observed_total']) == 30000 for row in proof['actual_months'])
    assert original == first_day()


@pytest.mark.parametrize('bad', [
    {'employer_identifier': 'wrong'}, {'insured_tax_number': '9876543210'},
    {'medical_case_reference': 'wrong'}, {'month': '2026-08-01'}, {'month': '2026-09-02'},
    {'amount': -1}, {'amount': 'NaN'}, {'amount': True}, {'amount': 5.2}, {'amount': '1.234'},
    {'amount_kind': 'unclassified'}, {'currency': 'EUR'}, {'received_on': '2026-09-27'},
    {'as_of': '2026-09-27'}, {'as_of': '2026-09-29'}, {'archive_reference': ' '},
    {'verification_reference': ''}, {'contract_reference': ''},
])
def test_unusable_or_wrong_employer_first_day_evidence_rejected(bad):
    packet = other_job(empty=True)
    packet['certificates'][0]['case_month'].update(bad)
    with pytest.raises(ValidationError):
        ExternalInsuranceEvidence.model_validate(packet)


@pytest.mark.parametrize('problem', ['missing_history', 'predated_average', 'wrong_average',
                                     'prior_employment', 'wrong_issuer', 'late_receipt'])
def test_first_day_requires_documented_first_employment_and_applicable_amount(problem):
    packet = other_job(empty=True)
    c = packet['certificates'][0]
    if problem == 'missing_history':
        c.pop('case_month')
    elif problem == 'predated_average':
        c['case_average_document']['issued_on'] = '2026-09-27'
    elif problem == 'wrong_average':
        c['case_average_daily'] = '1.01'
    elif problem == 'prior_employment':
        c['employed_from'] = '2026-09-01'
    elif problem == 'wrong_issuer':
        c['case_month']['document']['issuer'] = 'SYNTHETIC foreign issuer'
    elif problem == 'late_receipt':
        c['case_month']['received_on'] = '2026-09-29'
    with pytest.raises((ValidationError, PayrollSickLeaveDerivationError)):
        data = InsuranceEvidenceCreate(employee_id=1, case_start=packet['case_start'], total_service_months=120,
            recent_service_months=12, document_reference='SYNTHETIC employment', issued_on=packet['case_start'],
            request_key='SYNTHETIC-new', external_employment=packet)
        external_monthly_basis(first_day(), data.external_employment)


def test_several_employers_keep_employment_dates_and_nominal_vs_actual_without_synthetic_zeros():
    packet = other_job()
    second = deepcopy(other_job(empty=True)['certificates'][0])
    second.update(employment_kind='secondary', employer_identifier='SYNTHETIC-SECOND')
    second['case_month'].update(employer_identifier='SYNTHETIC-SECOND', contract_reference='SYNTHETIC JOB B')
    packet['certificates'].append(second)
    packet['declared_other_employer_identifiers'].append(second['employer_identifier'])
    packet = ExternalInsuranceEvidence.model_validate(packet)
    snapshot = external_monthly_basis(first_day(), packet)[0]
    proof = snapshot['monthly_source_proof']
    assert proof['documented_first_day_employers'] == ['SYNTHETIC-SECOND']
    assert all(m['employers_without_month_source'] == ['SYNTHETIC-SECOND'] for m in proof['actual_months'])
    assert all(D(m['observed_total']) == D('30000') for m in proof['actual_months'])
    assert D(snapshot['other_job_daily_averages']) == D('1000')
    packet.certificates.reverse()
    assert external_monthly_basis(first_day(), packet)[0] == snapshot


@pytest.mark.parametrize('percent', [50, 60, 70, 100])
def test_high_january_daily_ceiling_blocks_every_percentage_when_amount_differs(percent):
    with pytest.raises(PayrollSickLeaveDerivationError, match='January'):
        require_january_reference_invariance(amount=D('170000'), limited=False, percent=percent)


@pytest.mark.parametrize('bad', ['prior_zeros', 'wrong_average_issuer', 'observed_excess'])
def test_fabricated_history_unrelated_calculation_or_unallocated_excess_blocks_payment(bad):
    packet = other_job(empty=bad != 'observed_excess')
    certificate = packet['certificates'][0]
    if bad == 'prior_zeros':
        certificate['months'] = [dict(month='2026-08-01', contribution_bearing_earnings='0.00')]
    elif bad == 'wrong_average_issuer':
        certificate['case_average_document']['issuer'] = 'SYNTHETIC different employer'
    else:
        certificate['months'][0]['contribution_bearing_earnings'] = '160000.01'
    with pytest.raises(PayrollSickLeaveDerivationError):
        external_monthly_basis(first_day(), ExternalInsuranceEvidence.model_validate(packet))

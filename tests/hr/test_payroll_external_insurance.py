"""No real external wage documents: fixtures are explicitly synthetic."""
from copy import deepcopy
from datetime import date
from decimal import Decimal as D
import pytest
from pydantic import ValidationError
from app.schemas.payroll_external_insurance_evidence import ExternalInsuranceEvidence
from app.services.payroll_external_insurance_service import external_monthly_basis
from app.services.payroll_sick_leave_service import PayrollSickLeaveDerivationError


def external_payload(contract_id=1):
    doc=dict(reference='SYNTHETIC wage certificate',sha256='b'*64,issuer='SYNTHETIC employer',issued_on='2026-09-28')
    months=[dict(month=date(2025+(8+i)//12,(8+i)%12+1,1).isoformat(),contribution_bearing_earnings='30000.00') for i in range(12)]
    certificate=dict(employer_identifier='SYNTHETIC-MAIN',employment_kind='primary',insured_tax_number='1234567890',
        source_kind='employer_certificate',document=doc.copy(),employed_from='2020-01-01',months=months)
    return dict(employment_contract_id=contract_id,insured_tax_number='1234567890',case_start='2026-09-28',
        medical_case_reference='SYNTHETIC case',certificate_kind='electronic',medical_certificate=doc.copy(),
        employer_roster_document=doc.copy(),declared_other_employer_identifiers=['SYNTHETIC-MAIN'],certificates=[certificate])


@pytest.mark.parametrize('problem',['missing','duplicate','identity','no_primary','paper','old_registry','inactive'])
def test_incomplete_or_inapplicable_other_employer_documents(problem):
    payload=external_payload();certificate=payload['certificates'][0]
    if problem=='missing': payload['declared_other_employer_identifiers'].append('SYNTHETIC-SECOND')
    if problem=='duplicate': payload['certificates'].append(deepcopy(certificate))
    if problem=='identity':certificate['insured_tax_number']='9876543210'
    if problem=='no_primary':certificate['employment_kind']='secondary'
    if problem=='paper':payload['certificate_kind']='certified_paper_copy'
    if problem=='old_registry':
        payload['case_start']='2026-04-30';certificate['source_kind']='pfu_individual_registry'
    if problem=='inactive':certificate['employed_until']='2026-09-27'
    with pytest.raises(ValidationError):ExternalInsuranceEvidence(**payload)


def test_post_amendment_registry_and_certified_paper_copy():
    payload=external_payload();payload['certificates'][0]['source_kind']='pfu_individual_registry'
    payload['certificate_kind']='certified_paper_copy'
    payload['primary_employer_certification']=deepcopy(payload['medical_certificate'])
    assert ExternalInsuranceEvidence(**payload).certificate_kind=='certified_paper_copy'


def basis():
    return dict(reference_period_start=date(2026,8,1),reference_period_end=date(2026,8,31),
        eligible_earnings=D(50000),eligible_days=D(31),sources=[dict(source_type='earnings_history',
        source_period_start=date(2026,8,1),source_period_end=date(2026,8,31),earnings_amount=D(50000),
        eligible_days=D(31),source_reference='SYNTHETIC own source')])


def test_joint_ceiling_caps_own_wages_without_merging_jobs():
    payload=external_payload();payload['certificates'][0]['months']=[dict(month='2026-08-01',contribution_bearing_earnings='150000')]
    own=basis();result=external_monthly_basis(own,ExternalInsuranceEvidence(**payload))
    assert own['eligible_earnings']==D(22940) and own['eligible_days']==31
    assert result[0]['own_original_earnings']=='50000'
    assert result[0]['other_employer_earnings']=='150000'
    assert own['sources'][0]['earnings_amount']==22940


def test_undocumented_month_is_not_assumed_zero():
    payload=external_payload()
    with pytest.raises(PayrollSickLeaveDerivationError,match='every reference month'):
        external_monthly_basis(basis(),ExternalInsuranceEvidence(**payload))


def test_no_wage_fabrication_for_first_day_basis():
    own=basis();own['reference_period_start']=None
    with pytest.raises(PayrollSickLeaveDerivationError,match='first-day replacement'):
        external_monthly_basis(own,ExternalInsuranceEvidence(**external_payload()))

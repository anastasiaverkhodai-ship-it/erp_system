"""Synthetic fixtures exercise documented care; none are real medical evidence."""
from copy import deepcopy
from datetime import date
import pytest
from pydantic import ValidationError
from app.schemas.payroll_sick_care_evidence import SickChildCareEvidence
from app.schemas.payroll_insurance_evidence import InsuranceEvidenceCreate


def care_payload(category='child_outpatient'):
    doc = dict(reference='SYNTHETIC test document', sha256='a'*64,
               issuer='SYNTHETIC test issuer', issued_on='2026-09-28')
    payload = dict(category=category, medical_case_reference='SYNTHETIC case',
                   child_identity_reference='SYNTHETIC child', child_birth_date='2020-01-01',
                   care_start='2026-09-28', care_end='2026-10-04',
                   medical_certificate=doc.copy(), relationship_document=doc.copy())
    if category == 'child_inpatient':
        payload['joint_stay_document'] = doc.copy()
    if category == 'child_family':
        payload.update(child_birth_date='2010-01-01', exceptional_family_care_document=doc.copy())
    if category == 'usual_carer_ill':
        payload.update(child_birth_date='2025-01-01', usual_carer_illness_document=doc.copy())
    if category == 'child_rehabilitation':
        payload['rehabilitation_care_document'] = doc.copy()
    return payload


@pytest.mark.parametrize('category', ['child_outpatient','child_inpatient','child_family',
                                     'usual_carer_ill','child_rehabilitation'])
def test_care_category_requires_its_actual_documents(category):
    assert SickChildCareEvidence(**care_payload(category)).category == category


@pytest.mark.parametrize('category,field', [
    ('child_outpatient','medical_certificate'), ('child_outpatient','relationship_document'),
    ('child_inpatient','joint_stay_document'), ('usual_carer_ill','usual_carer_illness_document'),
    ('child_rehabilitation','rehabilitation_care_document'),
    ('child_family','exceptional_family_care_document')])
def test_missing_required_care_document_fails(category,field):
    payload=care_payload(category); payload.pop(field)
    with pytest.raises(ValidationError): SickChildCareEvidence(**payload)


@pytest.mark.parametrize('change', [dict(child_birth_date='2000-01-01'),
    dict(child_birth_date='2012-09-28'), dict(care_end='2026-10-12'),
    dict(child_birth_date='2027-01-01'), dict(care_end='2026-09-27')])
def test_age_and_day_limits_are_not_inferred(change):
    with pytest.raises(ValidationError): SickChildCareEvidence(**dict(care_payload(),**change))


def test_document_digest_and_packet_chronology():
    payload=care_payload(); payload['medical_certificate']['sha256']='invented'
    with pytest.raises(ValidationError): SickChildCareEvidence(**payload)
    payload=care_payload(); payload['medical_certificate']['issued_on']='2026-09-29'
    with pytest.raises(ValidationError,match='issued after'):
        InsuranceEvidenceCreate(employee_id=1,case_start='2026-09-28',total_service_months=120,
            recent_service_months=12,document_reference='SYNTHETIC',issued_on='2026-09-28',
            request_key='test',child_care=payload)


def test_chornobyl_child_cannot_confer_general_full_rate():
    payload=care_payload(); payload['chornobyl_child_document']=deepcopy(payload['medical_certificate'])
    with pytest.raises(ValidationError,match='parent or substitute'): SickChildCareEvidence(**payload)
    payload['parent_or_substitute_document']=deepcopy(payload['relationship_document'])
    with pytest.raises(ValidationError,match='medical care opinion'): SickChildCareEvidence(**payload)
    payload['chornobyl_care_opinion']=deepcopy(payload['medical_certificate'])
    assert SickChildCareEvidence(**payload).chornobyl_child_document
    payload['category']='child_rehabilitation'
    payload['rehabilitation_care_document']=deepcopy(payload['medical_certificate'])
    with pytest.raises(ValidationError,match='sick child under 14'): SickChildCareEvidence(**payload)


@pytest.mark.parametrize('category',['child_outpatient','child_sanatorium'])
def test_chornobyl_documented_whole_illness_is_not_limited_to_fourteen_days(category):
    payload=care_payload();payload.update(category=category,care_end='2026-10-31')
    for field in ('chornobyl_child_document','parent_or_substitute_document','chornobyl_care_opinion'):
        payload[field]=deepcopy(payload['medical_certificate'])
    care=SickChildCareEvidence(**payload)
    assert care.maximum_days is None

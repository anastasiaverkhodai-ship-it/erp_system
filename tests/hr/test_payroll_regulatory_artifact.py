"""Pure integrity boundaries for retained internal bytes and complete months."""
from copy import deepcopy
from datetime import date
from hashlib import sha256
from types import SimpleNamespace
import pytest
from pydantic import ValidationError
from app.schemas.payroll_regulatory_artifact import RegulatoryArtifactCreate
from app.services.payroll_regulatory_artifact_source import RegulatoryArtifactError,require_period
from app.services.payroll_regulatory_artifact_service import verify_retained_artifact,artifact_response
from app.services.payroll_regulatory_4df_native_projection import project_native_4df
from app.services.payroll_tax_policy_correction_source import source_hash
from tests.hr.test_payroll_regulatory_native_psp_4df import inputs,preview


def payload():
    return dict(request_key='SYNTHETIC-ARTIFACT',identity_review_ids={2:3},tax_office_code='2601',
        header=dict(filing_date='2026-10-19',report_number=1,territorial_code='UA80000000000093317',
            director_identity='0012345678',director_name='SYNTHETIC declared signatory',source_reference='SYNTHETIC header'))


def retained():
    packet=project_native_4df(**inputs())
    render=preview(packet);xml=render.pop('xml')
    source=dict(company_id=1,payroll_period_id=3,report_kind='4df',original_packet=packet)
    request=payload()
    row=SimpleNamespace(id=9,company_id=1,payroll_period_id=3,report_id=4,report_kind='4df',version=1,
        document_type='original',previous_artifact_id=None,previous_sha256=None,
        request=request,request_sha256=source_hash(request),source_snapshot=source,source_sha256=source_hash(source),
        xml_bytes=xml,xml_sha256=sha256(xml).hexdigest(),status='internal_review_only')
    row.manifest=dict(schema='payroll-internal-xml-artifact-v1',**{key:getattr(row,key) for key in (
        'company_id','payroll_period_id','report_id','report_kind','version','document_type','previous_artifact_id',
        'previous_sha256','request_sha256','source_sha256','xml_sha256')},render=render,emitted_packet=packet,
        official_generation='BLOCKED',statutory_mapping_approved=False,regulator_accepted=False)
    row.artifact_sha256=source_hash(row.manifest)
    return row


def test_retained_metadata_does_not_expose_personal_header_or_bytes():
    row=retained();out=artifact_response(row)
    assert out['official_generation']=='BLOCKED' and out['row_count']==2
    assert out['byte_length']==len(row.xml_bytes)
    assert 'xml_bytes' not in out and 'source_snapshot' not in out and 'request' not in out
    assert not out['statutory_mapping_approved'] and not out['regulator_accepted']


@pytest.mark.parametrize('field,value',[('xml_bytes',b'<changed/>'),('company_id',2),('version',2),
    ('xml_sha256','a'*64),('source_sha256','a'*64),('artifact_sha256','a'*64),('status','generated')])
def test_retained_artifact_tamper_is_not_accepted(field,value):
    row=retained();setattr(row,field,value)
    with pytest.raises(RegulatoryArtifactError):verify_retained_artifact(row)


@pytest.mark.parametrize('key,value',[('official_generation','AUTHORIZED'),('statutory_mapping_approved',True),('regulator_accepted',True)])
def test_rehashed_artifact_cannot_claim_filing_approval(key,value):
    row=retained();row.manifest[key]=value;row.artifact_sha256=source_hash(row.manifest)
    with pytest.raises(RegulatoryArtifactError):verify_retained_artifact(row)


@pytest.mark.parametrize('changes',[dict(status='draft'),dict(start_date=date(2026,9,2)),
    dict(end_date=date(2026,9,29)),dict(year=2025),dict(month=8)])
def test_complete_month_cannot_be_inferred_from_period_label(changes):
    values=dict(start_date=date(2026,9,1),end_date=date(2026,9,30),year=2026,month=9,status='finalized')
    require_period(SimpleNamespace(**values))
    with pytest.raises(RegulatoryArtifactError):require_period(SimpleNamespace(**{**values,**changes}))


@pytest.mark.parametrize('mutation',['company_tax','income_amount','missing_predecessor','original_predecessor','invalid_identity','accountant_pair'])
def test_client_cannot_inject_company_membership_amounts_or_false_chain(mutation):
    data=payload()
    if mutation=='company_tax':data['header']['company_tax_number']='99999999'
    elif mutation=='income_amount':data['gross_accrued']='1.00'
    elif mutation=='missing_predecessor':data['document_type']='correction'
    elif mutation=='original_predecessor':data['previous_artifact_id']=7
    elif mutation=='invalid_identity':data['identity_review_ids']={-1:3}
    else:data['header']['accountant_name']='Only name'
    with pytest.raises(ValidationError):RegulatoryArtifactCreate.model_validate(data)


def test_json_identity_keys_and_exact_declaration_are_supported():
    import json
    out=RegulatoryArtifactCreate.model_validate_json(json.dumps(payload()))
    assert out.identity_review_ids=={2:3}
    assert out.header.source_reference=='SYNTHETIC header'

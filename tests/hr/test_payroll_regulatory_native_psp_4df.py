"""Synthetic pure candidate projections: structural validity is not approval."""
from copy import deepcopy
from decimal import Decimal as D
import xml.etree.ElementTree as ET
import pytest
from app.services.payroll_regulatory_native_psp_4df import candidate_relief_codes
from app.services.payroll_regulatory_4df_native_projection import project_native_4df, project_4df_replacement
from app.services.payroll_regulatory_4df_native_document import build_native_4df_preview
from app.services.payroll_regulatory_form_fields import FormFieldError
from app.services.payroll_tax_policy_correction_source import source_hash


def inputs(codes=('02','04'), *, pit='0.00'):
    body=dict(schema='4df-native-psp-proof-v1',company_id=1,employee_id=2,payroll_period_id=3,
        income_month='2026-09',calculation_ids=[11,12],decision_id=7,decision_sha256='a'*64,
        source_scope_sha256='b'*64, normative_version='SYNTHETIC',normative_manifest_sha256='c'*64,
        selected_key='children_combined',benefit_applied='4000',candidate_codes=list(codes),
        statutory_result_ids=[21,22],pit_line_ids=[31,32],gross_accrued='4000',pit_accrued=pit,
        mapping_status='PENDING_APPROVAL',official_generation='BLOCKED',
        unresolved_dependencies=['CURRENT_APPENDIX2_PSP_CODE_VERIFICATION','INDEPENDENT_4DF_MAPPING_APPROVAL']
            + (['CURRENT_02_04_MULTIPLE_ROW_LAYOUT_VERIFICATION'] if len(codes)==2 else []))
    proof=dict(body,proof_sha256=source_hash(body))
    group=dict(company_id=1,employee_id=2,payroll_period_id=3,income_month='2026-09',
        payroll_calculation_ids=[11,12],reviewed_category_code='101',gross_accrued='4000.00',
        pit_accrued=pit,levy_accrued='200.00',pit_remitted=pit,levy_remitted='200.00',
        net_paid_amount=str(D('3800')-D(pit)),paid_amount_basis='NET_DISBURSEMENT',
        source_fingerprint='d'*64,taxpayer_identity=dict(tax_number='0012345678',
            evidence_reference='SYNTHETIC identity',reviewed_by=9))
    payment={2:dict(income_month='2026-09',gross_paid='4000.00',source_references=['SYNTHETIC gross-payment source'],source_fingerprint='e'*64)}
    return dict(company_id=1,payroll_period_id=3,income_month='2026-09',financial_groups=[group],psp_proofs=[proof],gross_payment_candidates=payment)


def preview(packet):
    return build_native_4df_preview(packet,header=dict(company_name='SYNTHETIC employer',
        company_tax_number='00123456',filing_date='2026-10-19',director_identity='0012345678',
        director_name='SYNTHETIC reviewer',report_number=1,territorial_code='UA80000000000093317',
        employment_count=1,civil_contract_count=0),tax_office_code='2601')


def test_combined_psp_preserves_one_financial_owner_and_blank_extra_amounts():
    packet=project_native_4df(**inputs())
    before=deepcopy(packet)
    result=preview(packet)
    root=ET.fromstring(result['xml'])
    amounts=root.findall('DECLARBODY/T1RXXXXG03A')
    assert [(item.attrib['ROWNUM'],item.text) for item in amounts]==[('1','4000.00')]
    assert [item.text for item in root.findall('DECLARBODY/T1RXXXXG08')]==['02','04']
    assert root.findtext('DECLARBODY/R01G03A')=='4000.00'
    assert result['physical_row_totals']['gross_accrued']=='4000.00'
    assert result['structure_valid'] and result['official_generation']=='BLOCKED'
    assert 'CURRENT_02_04_MULTIPLE_ROW_LAYOUT_VERIFICATION' in result['unresolved_dependencies']
    assert result['unprojected_sections']['section_ii']['field_count']==46
    assert result['unprojected_sections']['section_iii']['field_count']==13
    assert result['xml']==preview(packet)['xml'] and packet==before


def test_net_payment_is_not_gross_and_missing_amount_never_becomes_zero():
    data=inputs();data['gross_payment_candidates']=None
    packet=project_native_4df(**data)
    assert packet['rows'][0]['values']['gross_paid'] is None
    assert packet['source_totals']['gross_paid'] is None
    assert packet['missing_fields'][0]['reason']=='NET_DISBURSEMENT_DOES_NOT_ESTABLISH_GROSS_INCOME_PAID'
    with pytest.raises(FormFieldError,match='missing gross-income'):
        preview(packet)


@pytest.mark.parametrize('codes',[(),('01',),('02',),('03',),('04',)])
def test_single_or_absent_psp_code_has_exactly_one_row(codes):
    packet=project_native_4df(**inputs(codes))
    result=preview(packet)
    assert result['row_count']==1
    assert [row.text for row in ET.fromstring(result['xml']).findall('DECLARBODY/T1RXXXXG08')]==list(codes)


@pytest.mark.parametrize('report_type',['new','correction'])
def test_psp_removal_correction_reproduces_old_rows_and_separates_signed_delta(report_type):
    old=project_native_4df(**inputs())
    new=project_native_4df(**inputs((),pit='720.00'))
    original=deepcopy(old)
    correction=project_4df_replacement(old,new,report_type=report_type)
    assert [row['values']['correction_marker'] for row in correction['rows']]==[1,1,0]
    assert [{k:v for k,v in row['values'].items() if k!='correction_marker'} for row in correction['rows'][:2]]==[row['values'] for row in old['rows']]
    result=preview(correction)
    assert result['signed_reconciliation']['gross_accrued']=='0.00'
    assert result['signed_reconciliation']['pit_accrued']=='720.00'
    assert result['physical_row_totals']['gross_accrued']=='8000.00'
    assert 'AUTHENTIC_ACCEPTED_REPORT_ROW_LINEAGE' in result['unresolved_dependencies']
    root=ET.fromstring(result['xml'])
    assert root.findtext('DECLARBODY/'+('HZN' if report_type=='new' else 'HZU'))=='1'
    assert root.find('DECLARBODY/HZ') is None and old==original


@pytest.mark.parametrize('mutation',['amount','partial_peers','scope','code','gross_net_shortcut'])
def test_native_projection_refuses_source_disagreements(mutation):
    data=inputs()
    if mutation=='amount':data['financial_groups'][0]['pit_accrued']='1.00'
    elif mutation=='partial_peers':data['financial_groups'][0]['payroll_calculation_ids']=[11]
    elif mutation=='scope':data['financial_groups'][0]['company_id']=99
    elif mutation=='code':data['financial_groups'][0]['reviewed_category_code']='102'
    else:data['gross_payment_candidates'][2].pop('source_references')
    with pytest.raises(FormFieldError):project_native_4df(**data)


def test_tampered_packet_cannot_render_even_if_result_is_only_preview():
    packet=project_native_4df(**inputs())
    packet['rows'][1]['values']['gross_accrued']='4000.00'
    with pytest.raises(FormFieldError,match='integrity'):preview(packet)


def test_resealed_extra_amount_is_still_refused_by_physical_owner_contract():
    packet=project_native_4df(**inputs())
    packet['rows'][1]['values']['gross_accrued']='4000.00'
    packet['packet_sha256']=source_hash({k:v for k,v in packet.items() if k!='packet_sha256'})
    with pytest.raises(FormFieldError,match='omit all six'):preview(packet)


def test_native_selected_category_not_amount_determines_candidate_codes():
    decision=dict(mode='AUTHORITATIVE_CLAIM',entitlement=dict(status='APPLIED',applied='4000',
        selected_key='children_combined',candidates=[dict(key='children_combined',applicable=True,
            categories=['children_two_plus','disabled_child'],entitlement='4160')]))
    assert candidate_relief_codes(decision)==['02','04']
    decision['mode']='LEGACY_FROZEN_REPLAY'
    with pytest.raises(FormFieldError,match='classified PSP'):candidate_relief_codes(decision)
    decision['entitlement'].update(applied='0',status='NOT_APPLIED')
    assert candidate_relief_codes(decision)==[]


def test_unchanged_sources_do_not_generate_spurious_corrections():
    packet=project_native_4df(**inputs())
    with pytest.raises(FormFieldError,match='no changed rows'):project_4df_replacement(packet,packet)

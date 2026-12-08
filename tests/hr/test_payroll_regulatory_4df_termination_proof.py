"""Narrow date validation; a dict/positive amount alone cannot relax dates."""
from datetime import date
from decimal import Decimal as D
from dataclasses import replace
import pytest
from app.services.payroll_regulatory_form_fields import FormFieldError,map_review_row
from app.services.payroll_regulatory_4df_termination_proof import Native4DFPriorTerminationProof,_TOKEN
from tests.hr.test_payroll_regulatory_form_fields import row


def proof():
    # Synthetic in-process proof only; actual construction is exercised by PG.
    return Native4DFPriorTerminationProof(1,2,3,'0012345678','2026-10',date(2026,9,30),
        D('10000.00'),4,(5,),(6,),'a'*64,_TOKEN)


def values():
    return dict(row('4df'),termination_date='2026-09-30')


def test_prior_dismissal_requires_native_dated_payment_even_with_positive_gross():
    with pytest.raises(FormFieldError,match='native prior-dismissal'):
        map_review_row('4df',values(),reporting_month='2026-10')


def test_matching_native_proof_allows_only_the_prior_termination_cell():
    p=proof()
    result=map_review_row('4df',values(),reporting_month='2026-10',source_company_id=1,prior_termination_proof=p)
    assert result['xml_fields']['T1RXXXXG07D']=='30092026'
    metadata=result['verified_dependencies']['DATED_PRIOR_TERMINATION_PAYMENT']
    assert metadata['termination_event_id']==4 and metadata['payment_ids']==[5]
    assert metadata['statutory_mapping_approved'] is False
    assert result['statutory_mapping_approved'] is False


@pytest.mark.parametrize('change',[{'termination_date':'2026-08-31'}, {'taxpayer_identity':'0012345679'},
    {'gross_paid':'0.00'}, {'gross_paid':'9999.99'}, {'hire_date':'2026-09-01'},
    {'termination_date':'2026-11-01'}])
def test_proof_cannot_authorize_other_identity_amount_date_or_prior_hiring(change):
    with pytest.raises(FormFieldError):
        map_review_row('4df',{**values(),**change},reporting_month='2026-10',source_company_id=1,prior_termination_proof=proof())


@pytest.mark.parametrize('args',[{'source_company_id':2},{'source_company_id':None},
    {'prior_termination_proof':{'verified':True}}, {'prior_termination_proof':replace(proof(),_native_token=object())}])
def test_cross_company_and_json_or_untrusted_proof_rejected(args):
    kwargs=dict(source_company_id=1,prior_termination_proof=proof());kwargs.update(args)
    with pytest.raises(FormFieldError,match='native prior-dismissal'):
        map_review_row('4df',values(),reporting_month='2026-10',**kwargs)


def test_proof_cannot_be_smuggled_into_other_forms_or_unused_current_date():
    with pytest.raises(FormFieldError,match='only to 4DF'):
        map_review_row('d1',row('d1'),reporting_month='2026-10',prior_termination_proof=proof())
    with pytest.raises(FormFieldError,match='Unused'):
        map_review_row('4df',{**values(),'termination_date':'2026-10-10'},reporting_month='2026-10',
            source_company_id=1,prior_termination_proof=proof())


def test_current_month_dates_keep_existing_behavior_without_exception():
    result=map_review_row('4df',{**values(),'termination_date':'2026-10-10'},reporting_month='2026-10')
    assert result['xml_fields']['T1RXXXXG07D']=='10102026'
    assert 'DATED_PRIOR_TERMINATION_PAYMENT' not in result['verified_dependencies']


def test_original_xml_threads_exact_native_proof_without_relaxing_other_rows():
    import xml.etree.ElementTree as ET
    from app.services.payroll_regulatory_form_document import build_original_form_preview
    from tests.hr.test_payroll_regulatory_form_document import header
    kwargs=dict(reporting_month='2026-10',header=header('4df'),rows=[values()],tax_office_code='2601',source_company_id=1)
    result=build_original_form_preview('4df',**kwargs,prior_termination_proofs={1:proof()})
    assert result['structure_valid'] and result['official_generation']=='BLOCKED'
    assert ET.fromstring(result['xml']).findtext('DECLARBODY/T1RXXXXG07D')=='30092026'
    assert result['verified_row_dependencies']['1']['DATED_PRIOR_TERMINATION_PAYMENT']['payment_ids']==[5]
    with pytest.raises(FormFieldError,match='1-based'):
        build_original_form_preview('4df',**kwargs,prior_termination_proofs={2:proof()})

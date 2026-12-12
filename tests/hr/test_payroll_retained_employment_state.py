"""Synthetic native event chains; no external approval or DB connection."""
from copy import deepcopy
from datetime import date
import pytest
from app.services.payroll_retained_employment_state import prove_retained_employment_state
from app.services.payroll_employment_expansion_fresh import EmploymentExpansionError
from app.services.payroll_tax_policy_correction_source import source_hash

END=date(2026,9,30)


def contract():
    return dict(id=1,company_id=2,employee_id=3,start_date='2026-01-01',end_date=None,status='active',
        department_id=7,position_id=8,employment_kind='primary',work_arrangement='full_time',
        updated_at='2026-09-01T00:00:00+00:00')


def event(before,after,*,identifier=1,kind='termination',day='2026-10-10',parent=None,payload=None):
    return dict(id=identifier,company_id=2,employment_contract_id=1,event_type=kind,effective_date=day,
        before_state=deepcopy(before),after_state=deepcopy(after),order_number='SYNTHETIC-HR',
        reason='SYNTHETIC recorded HR facts',created_by=11,reversal_of_id=parent,request_payload=payload or {})


def test_unchanged_native_contract_does_not_invent_transitions():
    old=contract()
    frozen,proof=prove_retained_employment_state(frozen=old,current=old,events=[],period_end=END)
    assert frozen.end_date is None and proof['verified_later_events']==[]
    assert source_hash({k:v for k,v in proof.items() if k!='source_sha256'})==proof['source_sha256']


def test_paid_month_replay_retains_old_state_after_actual_later_termination():
    old=contract();after=dict(old,status='ended',end_date='2026-10-10');current=dict(after,updated_at='2026-10-10T12:00:00+00:00')
    frozen,proof=prove_retained_employment_state(frozen=old,current=current,events=[event(old,after)],period_end=END)
    assert frozen.status=='active' and frozen.end_date is None
    assert proof['current_contract']==current and proof['verified_later_events'][0]['after_state']==after
    assert old==contract()


def test_within_frozen_month_transition_is_not_silently_accepted_as_old_scope():
    old=contract();after=dict(old,status='ended',end_date='2026-09-10')
    with pytest.raises(EmploymentExpansionError,match='chain'):
        prove_retained_employment_state(frozen=old,current=after,events=[event(old,after,day='2026-09-10')],period_end=END)


def test_termination_cannot_smuggle_changed_contract_kind():
    old=contract();after=dict(old,status='ended',end_date='2026-10-10',employment_kind='external_secondary')
    with pytest.raises(EmploymentExpansionError,match='chain'):
        prove_retained_employment_state(frozen=old,current=after,events=[event(old,after)],period_end=END)


def test_full_authorized_transfer_then_termination_chain_is_required():
    old=contract();transfer=dict(old,department_id=9);after=dict(transfer,status='ended',end_date='2026-10-20')
    first=event(old,transfer,kind='transfer',payload={'department_id':9})
    last=event(transfer,after,identifier=2,day='2026-10-20')
    _,proof=prove_retained_employment_state(frozen=old,current=after,events=[first,last],period_end=END)
    assert len(proof['verified_later_events'])==2
    with pytest.raises(EmploymentExpansionError,match='chain'):
        prove_retained_employment_state(frozen=old,current=after,events=[last],period_end=END)


def test_exact_reversal_explains_metadata_change_without_rewriting_old_state():
    old=contract();after=dict(old,status='ended',end_date='2026-10-10')
    first=event(old,after);last=event(after,old,identifier=2,kind='reversal',parent=1)
    current=dict(old,updated_at='2026-10-10T14:00:00+00:00')
    _,proof=prove_retained_employment_state(frozen=old,current=current,events=[first,last],period_end=END)
    assert len(proof['verified_later_events'])==2


def test_unexplained_changed_metadata_is_not_blanket_ignored():
    old=contract();current=dict(old,updated_at='2026-10-10T14:00:00+00:00')
    with pytest.raises(EmploymentExpansionError,match='chain'):
        prove_retained_employment_state(frozen=old,current=current,events=[],period_end=END)


@pytest.mark.parametrize('field,value',[('company_id',9),('employee_id',9),('id',9)])
def test_other_identity_cannot_borrow_native_history(field,value):
    old=contract();current=dict(old);current[field]=value
    with pytest.raises(EmploymentExpansionError,match='identity'):
        prove_retained_employment_state(frozen=old,current=current,events=[],period_end=END)


def test_actual_native_hr_event_shape_omits_both_timestamp_fields():
    old=dict(contract(),created_at='2026-01-01T10:00:00+00:00')
    after=dict(old,status='ended',end_date='2026-10-10')
    current=dict(after,updated_at='2026-10-10T12:00:00+00:00')
    transition=event(old,after)
    for key in ('before_state','after_state'):
        transition[key]={k:v for k,v in transition[key].items() if k not in {'created_at','updated_at'}}
    frozen,proof=prove_retained_employment_state(frozen=old,current=current,events=[transition],period_end=END)
    assert frozen.end_date is None and len(proof['verified_later_events'])==1
    with pytest.raises(EmploymentExpansionError,match='creation metadata'):
        prove_retained_employment_state(frozen=old,current=dict(current,created_at='2026-02-01'),events=[transition],period_end=END)

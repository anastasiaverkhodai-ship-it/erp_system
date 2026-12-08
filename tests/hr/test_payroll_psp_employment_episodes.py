"""Synthetic native employment facts; no real approvals or database access."""
from copy import deepcopy
from dataclasses import replace
from datetime import date
from decimal import Decimal as D
import pytest
from app.services.payroll_psp_employment_episodes import (
    employer_episodes, employment_episode_proof, verified_employment_episode)
from app.services.payroll_psp_resolver import EventKind, VerifiedEvent, PSPBlocked
from test_payroll_psp_resolver import claim, document, resolve, K, C, Income, I


def contract(identifier=1, start='2026-01-01', end=None, **extra):
    return dict(id=identifier, company_id=1, employee_id=2, start_date=start, end_date=end,
                status='ended' if end else 'active', employment_kind='primary', **extra)


def facts(application=1):
    return dict(application_document_id=application, employer_elected=True,
        grounds=[dict(category='base', status='', document_ids=[], child_keys=[],
                     began_on=None, not_in_registered_marriage=None)], children=[],
        threshold_multiplier_elected=False, other_parent_not_using_multiplier=None,
        prohibited_simultaneous_budget_income=False, events=[])


def inputs(*, start='2026-10-01', old_end='2026-09-10', application='2026-10-02', terminated=True):
    old, new = facts(), facts(2)
    events = [dict(kind='employment_termination', occurred_on=old_end,
                   subject_key='employee', category=None)] if terminated else []
    context = dict(entitlement_claim_id=2, approved_lineage=[
        dict(claim_id=1, application_received_on='2026-01-01'),
        dict(claim_id=2, application_received_on=application)], lifecycle_events=events)
    return dict(company_id=1, employee_id=2, income_month=date(2026,10,1),
        contracts=[contract(end=old_end), contract(2, start=start)], claim_context=context,
        approved_claims={1:dict(facts=old),2:dict(facts=new)})


def verified(proof, *, month=date(2026,10,1), receipt=date(2026,10,2), events=()):
    app = document(K.APPLICATION, received=receipt, issued=receipt)
    entry = claim(application=app, received_on=receipt, events=events,
                  employment_episode=verified_employment_episode(proof))
    return resolve(entry, month=month)


def test_next_month_rehire_resumes_only_prior_termination():
    data = inputs()
    proof = employment_episode_proof(**data)
    event = VerifiedEvent(EventKind.TERMINATION,date(2026,9,10),proof_id='SYNTHETIC:TERMINATION')
    assert proof['superseded_termination_dates'] == ['2026-09-10']
    assert verified(proof,events=(event,)).applied == D('1664')


def test_old_application_cannot_carry_across_new_native_employment():
    data = inputs(application='2026-01-01')
    proof = employment_episode_proof(**data)
    assert proof['not_applied_reason'] == 'REEMPLOYMENT_REQUIRES_NEW_APPROVED_APPLICATION'
    assert verified(proof,receipt=date(2026,1,1)).applied == 0


def test_gap_without_a_claim_termination_still_requires_a_new_application():
    data = inputs(application='2026-01-01',terminated=False)
    assert employment_episode_proof(**data)['not_applied_reason'] == 'REEMPLOYMENT_REQUIRES_NEW_APPROVED_APPLICATION'


def test_unchanged_same_month_rehire_is_one_monthly_deduction():
    data = inputs(start='2026-10-20',old_end='2026-10-10',application='2026-10-20')
    proof = employment_episode_proof(**data)
    assert proof['same_month_scope'] == 'UNCHANGED_ENTITLEMENT_SINGLE_EMPLOYEE_MONTH'
    entry = claim(application=document(K.APPLICATION,received=date(2026,10,20)),received_on=date(2026,10,20),
                  employment_episode=verified_employment_episode(proof))
    incomes=(Income('SYNTHETIC:OLD',1,2,date(2026,10,1),D(1000),I.SALARY),
             Income('SYNTHETIC:NEW',1,2,date(2026,10,1),D(2000),I.SALARY))
    assert resolve(entry,month=date(2026,10,1),incomes=incomes).applied == D(1664)


def test_same_month_total_crossing_limit_gets_no_deduction():
    data=inputs(start='2026-10-20',old_end='2026-10-10',application='2026-10-20')
    entry=claim(application=document(K.APPLICATION,received=date(2026,10,20)),received_on=date(2026,10,20),
                employment_episode=verified_employment_episode(employment_episode_proof(**data)))
    incomes=tuple(Income(str(i),1,2,date(2026,10,1),D(3000),I.SALARY) for i in range(2))
    assert resolve(entry,month=date(2026,10,1),incomes=incomes).applied==0


def test_changed_same_month_entitlement_is_not_silently_upgraded():
    data=inputs(start='2026-10-20',old_end='2026-10-10',application='2026-10-20')
    data['approved_claims'][2]['facts']['grounds'][0]['category']='highest_awards'
    with pytest.raises(PSPBlocked,match='CHANGED_ENTITLEMENT'):
        employment_episode_proof(**data)


def test_new_ground_can_apply_in_month_after_rehire():
    data=inputs(start='2026-09-20',old_end='2026-09-10',application='2026-09-20')
    data['approved_claims'][2]['facts']['grounds'][0]['category']='highest_awards'
    assert employment_episode_proof(**data)['not_applied_reason'] is None


def test_continuing_internal_contract_is_one_employer_episode():
    rows=[contract(end='2026-09-10'),dict(contract(2),employment_kind='internal_secondary')]
    native, episodes=employer_episodes(rows,company_id=1,employee_id=2,through_day=date(2026,10,31))
    assert len(episodes)==1 and episodes[0]['end_date'] is None
    data=inputs(); data['contracts']=rows
    with pytest.raises(PSPBlocked,match='CONTRADICTS_NATIVE_CONTRACTS'):
        employment_episode_proof(**data)


def test_partial_contract_end_without_false_employer_event_keeps_context_v1():
    data=inputs(terminated=False)
    data['contracts']=[contract(end='2026-09-10'),dict(contract(2),employment_kind='internal_secondary')]
    assert employment_episode_proof(**data) is None


def test_touching_calendar_days_are_new_contract_episode_but_overlap_is_not():
    rows=[contract(end='2026-09-10'),contract(2,start='2026-09-11')]
    assert len(employer_episodes(rows,company_id=1,employee_id=2,through_day=date(2026,10,31))[1])==2
    rows[1]['start_date']='2026-09-10'
    assert len(employer_episodes(rows,company_id=1,employee_id=2,through_day=date(2026,10,31))[1])==1


@pytest.mark.parametrize('kind',[EventKind.EMPLOYEE_DEATH,EventKind.RESIDENCY_LOST,EventKind.VIOLATION])
def test_new_employment_does_not_restore_other_losses(kind):
    proof=employment_episode_proof(**inputs())
    event=VerifiedEvent(kind,date(2026,9,10),proof_id='SYNTHETIC:UNRELATED-LOSS')
    assert verified(proof,events=(event,)).applied==0


@pytest.mark.parametrize('field,value',[('company_id',9),('employee_id',9),('employment_kind','unknown'),('status','active')])
def test_invalid_or_other_tenant_employment_rejected(field,value):
    data=inputs();data['contracts'][0][field]=value
    with pytest.raises(PSPBlocked): employment_episode_proof(**data)


def test_repeated_contract_id_and_missing_approved_claim_are_rejected():
    data=inputs();data['contracts'][1]['id']=1
    with pytest.raises(PSPBlocked): employment_episode_proof(**data)
    data=inputs();del data['approved_claims'][1]
    with pytest.raises(PSPBlocked,match='MEMBERSHIP'): employment_episode_proof(**data)


def test_future_employment_does_not_change_old_context():
    data=inputs(terminated=False)
    data['contracts']=[contract(),contract(2,start='2027-01-01')]
    assert employment_episode_proof(**data) is None


def test_cancelled_contract_cannot_hold_employer_relationship_open():
    data=inputs();data['contracts'].append(dict(contract(3),status='cancelled'))
    assert len(employment_episode_proof(**data)['contracts'])==2


def test_old_termination_still_blocks_absent_actual_rehire():
    data=inputs();data['contracts']=data['contracts'][:1]
    proof=employment_episode_proof(**data)
    assert proof['not_applied_reason']=='AFTER_LAST_ELIGIBLE_EMPLOYEE_MONTH'
    assert verified(proof).applied==0


def test_proof_tampering_is_rejected():
    proof=employment_episode_proof(**inputs())
    proof['superseded_termination_dates']=[]
    with pytest.raises(PSPBlocked,match='PROOF'): verified_employment_episode(proof)


def test_last_month_retains_eligibility_and_no_implicit_yearly_application():
    data=inputs();data['income_month']=date(2026,9,1)
    data['claim_context']['entitlement_claim_id']=1
    proof=employment_episode_proof(**data)
    assert proof['not_applied_reason'] is None
    assert verified(proof,month=date(2026,9,1),receipt=date(2026,1,1)).applied==D(1664)

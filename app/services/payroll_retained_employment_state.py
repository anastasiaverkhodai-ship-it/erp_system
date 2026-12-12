"""Authenticate later native HR transitions without editing a frozen source."""
from datetime import date
from types import SimpleNamespace
from app.services.payroll_tax_policy_correction_source import snapshot_row,source_hash
from app.services.payroll_employment_expansion_fresh import EmploymentExpansionError as Error

TERMS={'department_id','position_id','employment_kind','work_arrangement'}


def _business(snapshot):
    # Native HR event after_state is captured before SQL updates updated_at.
    # This one metadata field may differ; its explanation is retained below.
    return {key:value for key,value in snapshot.items() if key not in {'created_at','updated_at'}}


def prove_retained_employment_state(*,frozen,current,events,period_end):
    """Only exact native before/after chains outside the frozen month qualify."""
    if set(frozen)!=set(current) or any(frozen[key]!=current[key] for key in ('id','company_id','employee_id')):
        raise Error('Frozen employment identity or schema changed')
    if frozen.get('created_at') != current.get('created_at'):
        raise Error('Frozen employment creation metadata changed')
    if frozen==current:
        used=[]
    else:
        wanted=_business(frozen);actual=_business(current)
        records=sorted(events,key=lambda row:row['id'])
        if len({row['id'] for row in records})!=len(records):
            raise Error('Duplicate native employment transition')
        # A source may already incorporate an earlier future-effective event.
        # Find the exact frozen state in the full recorded transition sequence;
        # never accept an arbitrary subset or omit a later transition.
        candidates=[]
        for index,event in enumerate(records):
            if _business(event['before_state'])!=wanted:
                continue
            state=wanted;used=[];prior={row['id']:row for row in records[:index]}
            try:
                for transition in records[index:]:
                    day=date.fromisoformat(transition['effective_date'])
                    before,after=_business(transition['before_state']),_business(transition['after_state'])
                    if (transition['company_id']!=frozen['company_id'] or transition['employment_contract_id']!=frozen['id']
                            or day<=period_end or before!=state or not transition['order_number'] or not transition['reason']
                            or transition['created_by'] is None or set(before)!=set(after)):
                        raise Error('Unproven later native employment transition')
                    changed={key for key in before if before[key]!=after[key]}
                    kind=transition['event_type']
                    if kind=='termination':
                        if (transition['reversal_of_id'] is not None or changed-{'status','end_date'}
                                or before['status']!='active' or before['end_date'] is not None
                                or after['status']!='ended' or after['end_date']!=day.isoformat()):
                            raise Error('Invalid documented termination projection')
                    elif kind=='transfer':
                        if transition['reversal_of_id'] is not None or not changed or changed-TERMS:
                            raise Error('Invalid documented transfer projection')
                        if any(transition['request_payload'].get(key)!=after[key] for key in changed):
                            raise Error('Transfer differs from its actual native command')
                    elif kind=='reversal':
                        original=prior.get(transition['reversal_of_id'])
                        if original is None or after!=_business(original['before_state']):
                            raise Error('Reversal has no exact earlier native state')
                    else:
                        raise Error('Unsupported later employment transition')
                    state=after;used.append(transition);prior[transition['id']]=transition
                if state!=actual:raise Error('Native employment transitions do not reach current state')
                candidates.append(used)
            except Error:
                continue
        if not candidates:
            raise Error('Later contract changes require an exact native dated employment-event chain')
        # Identical before states may recur after a genuine reversal. The full
        # earliest valid suffix retains the maximum documentary explanation.
        used=max(candidates,key=len)
    body=dict(schema='payroll-retained-employment-state-v1',frozen_contract=frozen,
        current_contract=current,verified_later_events=used,period_end=period_end.isoformat())
    proof=dict(body,source_sha256=source_hash(body))
    values=dict(frozen)
    for key in ('start_date','end_date'):
        values[key]=date.fromisoformat(values[key]) if values[key] is not None else None
    return SimpleNamespace(**values),proof


async def load_retained_employment_state(db,*,frozen,current,period_end):
    from sqlalchemy import select
    from app.models.employment_event import EmploymentEvent
    events=list((await db.scalars(select(EmploymentEvent).where(EmploymentEvent.company_id==current.company_id,
        EmploymentEvent.employment_contract_id==current.id,EmploymentEvent.effective_date>period_end)
        .order_by(EmploymentEvent.id).execution_options(populate_existing=True))).all())
    return prove_retained_employment_state(frozen=frozen,current=snapshot_row(current),
        events=[snapshot_row(row) for row in events],period_end=period_end)

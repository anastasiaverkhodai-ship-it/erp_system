"""Derive new-contract salary inputs without reopening frozen employer payroll.

This module is a pending reviewed-application building block. Its writer is
private and must only be called inside the complete employment expansion whose
SQL guard authenticates Request/Review and exact fresh output membership.
"""
from datetime import timedelta,time
from decimal import Decimal as D
from sqlalchemy import select
from sqlalchemy.orm import aliased
from app.models.employment_event import EmploymentEvent
from app.models.payroll import PayrollInput,PayrollInputSalarySlice
from app.models.payroll_tax import PayrollEmployeeTaxProfile,PayrollStatutoryBaseRule
from app.services.payroll_input_service import (_contract_period_intersection,_derive_monthly_norm,
    _derive_time_quantities,_load_schedule_assignments,_load_schedule_days,_load_attendance,
    _load_salary_rates,_validate_salary_coverage)
from app.services.payroll_tax_policy_boundaries import tax_policy_boundaries
from app.services.payroll_tax_policy_correction_source import canonical,source_hash,snapshot_row


class EmploymentExpansionError(ValueError):
    pass


def _schedule_day_snapshot(row):
    return canonical({column.name:(getattr(row,column.name).isoformat() if isinstance(getattr(row,column.name),time)
        else getattr(row,column.name)) for column in row.__table__.columns})


async def _scope_boundaries(db,*,company_id,scope_id,contract,start,end):
    boundaries=set(await tax_policy_boundaries(db,company_id=company_id,contract_id=contract.id,start=start,end=end))
    if scope_id is None:
        return sorted(boundaries)
    from app.services.payroll_tax_policy_correction_context import _scope_chain
    scopes=await _scope_chain(db,company_id,scope_id)
    if any(row.employee_id!=contract.employee_id for row in scopes):
        raise EmploymentExpansionError('Historical policy scope belongs to another employee')
    ids=[row.id for row in scopes]
    for model,selector in ((PayrollEmployeeTaxProfile,PayrollEmployeeTaxProfile.employment_contract_id==contract.id),
            (PayrollStatutoryBaseRule,(PayrollStatutoryBaseRule.employment_kind.is_(None))|
                (PayrollStatutoryBaseRule.employment_kind==contract.employment_kind))):
        rows=list((await db.scalars(select(model).where(model.company_id==company_id,
            model.correction_scope_id.in_(ids),selector,model.effective_from<=end,
            (model.effective_to.is_(None)) | (model.effective_to>=start)).order_by(model.id).execution_options(populate_existing=True))).all())
        for row in rows:
            if start<row.effective_from<=end:boundaries.add(row.effective_from)
            if row.effective_to is not None and start<=row.effective_to<end:boundaries.add(row.effective_to+timedelta(days=1))
    return sorted(boundaries)


async def capture_fresh_salary_input(db,*,company_id,period,contract,norm_evidence,scope_id=None):
    # Native calendar/rate validation is a business conflict in this workflow.
    # Preserve the original rejection, and never synthesize missing input facts.
    from app.services.payroll_input_service import PayrollInputError
    try:
        return await _capture_fresh_salary_input(db,company_id=company_id,period=period,
            contract=contract,norm_evidence=norm_evidence,scope_id=scope_id)
    except PayrollInputError as exc:
        raise EmploymentExpansionError(str(exc)) from exc


async def _capture_fresh_salary_input(db,*,company_id,period,contract,norm_evidence,scope_id=None):
    if (contract.company_id!=company_id or period.company_id!=company_id
            or contract.contract_type!='standard' or contract.employment_kind not in
                {'primary','internal_secondary','external_secondary'}
            or norm_evidence.employment_contract_id!=contract.id):
        raise EmploymentExpansionError('Fresh salary source ownership or classification mismatch')
    existing=await db.scalar(select(PayrollInput.id).where(PayrollInput.company_id==company_id,
        PayrollInput.payroll_period_id==period.id,PayrollInput.employment_contract_id==contract.id))
    if existing is not None:
        raise EmploymentExpansionError('Fresh employment must have no existing payroll input')
    start,end=_contract_period_intersection(contract,period)
    reverse=aliased(EmploymentEvent)
    hires=list((await db.scalars(select(EmploymentEvent).where(EmploymentEvent.company_id==company_id,
        EmploymentEvent.employment_contract_id==contract.id,EmploymentEvent.event_type=='hire',
        ~select(reverse.id).where(reverse.company_id==company_id,reverse.reversal_of_id==EmploymentEvent.id).exists())
        .order_by(EmploymentEvent.id).execution_options(populate_existing=True))).all())
    if len(hires)!=1 or hires[0].effective_date!=contract.start_date or not hires[0].order_number or not hires[0].reason:
        raise EmploymentExpansionError('Exact unreversed native new-hire order required')
    monthly_norm=await _derive_monthly_norm(db,company_id=company_id,contract=contract,period=period)
    scheduled,worked,leave,sick=await _derive_time_quantities(db,company_id=company_id,
        employment_contract_id=contract.id,date_from=start,date_to=end)
    if worked<=0:
        raise EmploymentExpansionError('Fresh expansion needs positive actual recorded salary work')
    if leave or sick:
        raise EmploymentExpansionError('Fresh leave or sick pay requires complete dedicated new-source integration')
    # Full-time evidence is explicit and independently reviewed; it is not
    # manufactured from a five-day week or another employee's schedule.
    if norm_evidence.full_time_norm_minutes<monthly_norm:
        raise EmploymentExpansionError('Full-time norm is below the native assigned monthly norm')
    rates=await _load_salary_rates(db,company_id=company_id,employment_contract_id=contract.id,date_from=start,date_to=end)
    covered=_validate_salary_coverage(rates,date_from=start,date_to=end)
    if any(rate.currency_code!='UAH' or rate.rate_type!='monthly' for rate in rates):
        raise EmploymentExpansionError('Fresh salary expansion currently requires native monthly UAH rates')
    boundaries=await _scope_boundaries(db,company_id=company_id,scope_id=scope_id,contract=contract,start=start,end=end)
    slices=[]
    for rate,first,last in covered:
        starts=[first,*[day for day in boundaries if first<day<=last]]
        for index,day in enumerate(starts):
            stop=starts[index+1]-timedelta(days=1) if index+1<len(starts) else last
            part_scheduled,part_worked,part_leave,part_sick=await _derive_time_quantities(db,company_id=company_id,
                employment_contract_id=contract.id,date_from=day,date_to=stop)
            if part_leave or part_sick:
                raise EmploymentExpansionError('Unclassified fresh non-salary source')
            slices.append(dict(salary_rate_id=rate.id,salary_rate_type=rate.rate_type,salary_rate_amount=rate.amount,
                currency_code=rate.currency_code,effective_from=day,effective_to=stop,
                scheduled_minutes=part_scheduled,worked_minutes=part_worked))
    if sum(row['scheduled_minutes'] for row in slices)!=scheduled or sum(row['worked_minutes'] for row in slices)!=worked:
        raise EmploymentExpansionError('Native fresh salary slice minutes do not reconcile')
    assignments=await _load_schedule_assignments(db,company_id=company_id,employment_contract_id=contract.id,
        date_from=period.start_date,date_to=period.end_date)
    days=await _load_schedule_days(db,company_id=company_id,schedule_ids={row.work_schedule_id for row in assignments})
    attendance=await _load_attendance(db,company_id=company_id,employment_contract_id=contract.id,date_from=start,date_to=end)
    body=canonical(dict(schema='payroll-employment-fresh-salary-v1',company_id=company_id,
        employee_id=contract.employee_id,payroll_period_id=period.id,employment_contract_id=contract.id,
        contract=snapshot_row(contract),hire=snapshot_row(hires[0]),parent_tax_scope_id=scope_id,
        input_values=dict(monthly_norm_minutes=monthly_norm,scheduled_minutes=scheduled,worked_minutes=worked,
            leave_days=0,sick_days=0,manual_adjustment_amount=D(0),manual_adjustment_reason=None,source='system'),
        salary_slices=slices,minimum_wage_context=norm_evidence.model_dump(mode='json',exclude={'employment_contract_id'}),
        schedule_assignments=[snapshot_row(row) for row in assignments],
        schedule_days=[_schedule_day_snapshot(row) for row in sorted(days.values(),key=lambda row:row.id)],
        attendance=[snapshot_row(row) for row in sorted(attendance.values(),key=lambda row:row.id)],
        salary_rates=[snapshot_row(row) for row in rates],policy_boundaries=boundaries))
    return dict(body,source_sha256=source_hash(body))


async def _materialize_reviewed_fresh_input(db,*,company_id,period,contract,proof,actor_id):
    """Private atomic writer; dedicated expansion SQL review seal is mandatory."""
    if (proof.get('schema')!='payroll-employment-fresh-salary-v1'
            or proof.get('source_sha256')!=source_hash({key:value for key,value in proof.items() if key!='source_sha256'})
            or proof.get('company_id')!=company_id or proof.get('payroll_period_id')!=period.id
            or proof.get('employment_contract_id')!=contract.id):
        raise EmploymentExpansionError('Invalid reviewed fresh salary input proof')
    if await db.scalar(select(PayrollInput.id).where(PayrollInput.company_id==company_id,
        PayrollInput.payroll_period_id==period.id,PayrollInput.employment_contract_id==contract.id)) is not None:
        raise EmploymentExpansionError('Fresh source was already materialized')
    values=dict(proof['input_values']);values['manual_adjustment_amount']=D(values['manual_adjustment_amount'])
    source=PayrollInput(company_id=company_id,payroll_period_id=period.id,
        employment_contract_id=contract.id,created_by=actor_id,**values)
    db.add(source);await db.flush()
    for item in proof['salary_slices']:
        values=dict(item);values['salary_rate_amount']=D(values['salary_rate_amount'])
        for key in ('effective_from','effective_to'):
            values[key]=__import__('datetime').date.fromisoformat(values[key])
        db.add(PayrollInputSalarySlice(company_id=company_id,payroll_input_id=source.id,**values))
    await db.flush()
    return source

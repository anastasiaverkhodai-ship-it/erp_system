"""Versioned actual paid-income evidence for reviewed PSP recovery settlements.

A source-attribution record never proves tax remittance or dates the original
withholding anew. Other-income principal and penalties remain separate.
"""
import json
from datetime import date
from decimal import Decimal as D
from hashlib import sha256
from sqlalchemy import select
from app.models.company import Company
from app.models.payroll import PayrollCalculation, PayrollCalculationLine, PayrollPeriod
from app.models.payroll_statutory import PayrollStatutoryResult, PayrollStatutoryResultLine
from app.models.payroll_paid_income import PayrollPaidIncome
from app.models.payroll_disbursement import PayrollDisbursement
from app.models.payroll_advance import PayrollAdvance
from app.models.payroll_psp_recovery import PayrollPSPRecoveryEvent as Event
from app.models.journal_entry import JournalEntry
from app.services.payroll_paid_income_calculation import PaidIncomeError,money
from app.services.payroll_tax_policy_correction_source import canonical,source_hash
from app.services.payroll_regulatory_payment_evidence import active_posted_journal_query
from app.services.payroll_psp_recovery_paid_source import verify_recovery_paid_math

SCHEMA='PAYROLL_PAID_INCOME_V2'
POLICY='REVIEWED_RECOVERY_FINAL_RESIDUAL_V1'


def recovery_allocation_from_body(body,record):
    try:
        if (body['schema']!=SCHEMA or body['policy']!=POLICY or body['tax_remittance_inferred'] is not False
            or body['company_id']!=record.company_id or body['payment_id']!=record.payroll_disbursement_id
            or body['journal_id']!=record.journal_entry_id):raise ValueError
        proof=body['recovery_paid_source'];event=body['recovery_event_source']
        verify_recovery_paid_math(proof,event_source=event)
        if (body['recovery_event_source_sha256']!=source_hash(event) or event['paid_income']!=proof
            or proof['company_id']!=body['company_id'] or proof['calculation_id']!=body['calculation_id']
            or body['allocation']!=proof['result']['allocation'] or body['component_evidence']!=proof['component_evidence']
            or body['monthly_source']!=proof['monthly_source'] or body['accrual_month']!=proof['accrual_month']
            or money(body['cash'])!=money(proof['result']['settlement']['cash'])
            or money(body['non_tax_withheld'])!=money(proof['result']['settlement']['ordinary_withheld'])
            or body['statutory_result_id']!=event['income']['statutory']['id']
            or body['statutory_line_ids']!=sorted(row['id'] for row in event['income']['tax_lines'])
            or body['payment_date']!=event['payload']['collection_date']):raise ValueError
        date.fromisoformat(body['payment_date']);date.fromisoformat(body['accrual_month']+'-01')
        return body
    except (ValueError,TypeError,KeyError,AttributeError) as exc:
        raise PaidIncomeError('Corrupt recovery paid-income snapshot') from exc


async def freeze_recovery_paid_income(db,*,company_id,payment,journal):
    """Return None only when this is not a native recovery paired payment."""
    event=await db.scalar(select(Event).where(Event.company_id==company_id,Event.disbursement_id==payment.id))
    if event is None:return None
    if event.kind!='withholding' or event.income_calculation_id!=payment.payroll_calculation_id:
        raise PaidIncomeError('Paired recovery earning source mismatch')
    proof=verify_recovery_paid_math(event.source_snapshot.get('paid_income'),event_source=event.source_snapshot)
    if event.source_sha256!=source_hash(event.source_snapshot):raise PaidIncomeError('Recovery source hash mismatch')
    calc=await db.get(PayrollCalculation,payment.payroll_calculation_id)
    period=await db.get(PayrollPeriod,calc.payroll_period_id)
    from app.services.payroll_paid_income_service import salary_deadline
    company=await db.get(Company,company_id)
    following=date(period.start_date.year+(period.start_date.month==12),period.start_date.month%12+1,1)
    nominal=following.replace(day=company.salary_payment_day)
    deadline=await salary_deadline(db,company_id=company_id,contract_id=calc.employment_contract_id,nominal=nominal)
    types=sorted(set((await db.scalars(select(PayrollCalculationLine.line_type).where(
        PayrollCalculationLine.company_id==company_id,PayrollCalculationLine.payroll_calculation_id==calc.id))).all()))
    body=canonical(dict(schema=SCHEMA,policy=POLICY,company_id=company_id,payment_id=payment.id,journal_id=journal.id,
        calculation_id=calc.id,statutory_result_id=event.source_snapshot['income']['statutory']['id'],
        statutory_line_ids=sorted(row['id'] for row in event.source_snapshot['income']['tax_lines']),
        allocation=proof['result']['allocation'],monthly_source=proof['monthly_source'],cash=payment.amount,
        non_tax_withheld=payment.withheld_amount,payment_date=payment.payment_date,accrual_month=proof['accrual_month'],
        nominal_salary_due_date=nominal,salary_deadline=deadline,income_line_types=types,tax_remittance_inferred=False,
        component_evidence=proof['component_evidence'],component_issue=None,recovery_event_id=event.id,
        recovery_event_source_sha256=event.source_sha256,recovery_event_source=event.source_snapshot,recovery_paid_source=proof))
    from app.services.payroll_paid_income_service import canonical as dumps
    record=PayrollPaidIncome(company_id=company_id,payroll_disbursement_id=payment.id,journal_entry_id=journal.id,
        snapshot_json=dumps({'body':body,'sha256':sha256(dumps(body).encode()).hexdigest()}))
    recovery_allocation_from_body(body,record)
    await validate_recovery_paid_income(db,company_id=company_id,calculation=calc,period=period,record=record,body=body)
    db.add(record);await db.flush();return body


async def validate_recovery_paid_income(db,*,company_id,calculation,period,record,body):
    recovery_allocation_from_body(body,record)
    event=await db.get(Event,body['recovery_event_id'])
    payment=await db.get(PayrollDisbursement,record.payroll_disbursement_id)
    if (event is None or payment is None or event.company_id!=company_id or event.kind!='withholding'
        or event.disbursement_id!=payment.id or event.income_calculation_id!=calculation.id
        or payment.payroll_calculation_id!=calculation.id or payment.employee_id!=event.employee_id
        or body['recovery_event_source']!=event.source_snapshot or body['recovery_event_source_sha256']!=event.source_sha256
        or period.company_id!=company_id or period.id!=calculation.payroll_period_id
        or body['accrual_month']!=period.start_date.strftime('%Y-%m')
        or body['payment_date']!=payment.payment_date.isoformat() or event.occurred_on!=payment.payment_date
        or money(body['cash'])!=money(payment.amount) or money(body['non_tax_withheld'])!=money(payment.withheld_amount)):
        raise PaidIncomeError('Recovery paid-income identity differs from native actual settlement')
    for journal_id in (record.journal_entry_id,event.journal_entry_id):
        if not await db.scalar(active_posted_journal_query(company_id=company_id,journal_entry_id=journal_id)):
            raise PaidIncomeError('Recovery paid-income requires active actual payment and collection journals')
    result=await db.scalar(select(PayrollStatutoryResult).where(PayrollStatutoryResult.company_id==company_id,
        PayrollStatutoryResult.payroll_calculation_id==calculation.id))
    lines=list((await db.scalars(select(PayrollStatutoryResultLine).where(PayrollStatutoryResultLine.company_id==company_id,
        PayrollStatutoryResultLine.payroll_statutory_result_id==result.id))).all()) if result else []
    if result is None or result.id!=body['statutory_result_id'] or sorted(row.id for row in lines)!=body['statutory_line_ids']:
        raise PaidIncomeError('Recovery paid-income lost actual statutory source')
    totals={'gross':money(result.gross_amount),'pit':sum((money(row.amount) for row in lines if row.component=='personal_income_tax'),D(0)),
        'levy':sum((money(row.amount) for row in lines if row.component=='military_levy'),D(0))}
    if any(money(body['monthly_source'][key])!=value for key,value in totals.items()):raise PaidIncomeError('Recovery paid-income statutory amounts changed')
    native_types=sorted(set((await db.scalars(select(PayrollCalculationLine.line_type).where(PayrollCalculationLine.company_id==company_id,PayrollCalculationLine.payroll_calculation_id==calculation.id))).all()))
    if body['income_line_types']!=native_types:raise PaidIncomeError('Recovery income types differ from native earning source')
    from app.services.payroll_paid_income_components import load_component_sources
    if await load_component_sources(db,company_id=company_id,calculation=calculation,period=period)!=body['component_evidence']['body']['sources']:
        raise PaidIncomeError('Recovery paid-income earning sources changed')


async def read_recovery_paid_income(db,*,company_id,payroll_calculation_id):
    """Follow actual earning ancestors without applying the obsolete net cap."""
    from app.services.payroll_sick_financial_sources import sick_settlement_chain
    from app.services.payroll_paid_income_service import allocation_from_record,validate_live_paid_income,report_month_for_record
    from app.services.payroll_regulatory_withholding_source_reconciliation import load_company_calculation
    calc = await load_company_calculation(
        db, company_id=company_id, payroll_calculation_id=payroll_calculation_id
    )
    ids=await sick_settlement_chain(db,company_id=company_id,calculation_id=calc.id)
    events=list((await db.scalars(select(Event).where(Event.company_id==company_id,Event.income_calculation_id.in_(ids)).order_by(Event.id))).all())
    if not events:return None
    rows=[];issues=[]
    payments=list((await db.scalars(select(PayrollDisbursement).where(PayrollDisbursement.company_id==company_id,
        PayrollDisbursement.payroll_calculation_id.in_(ids)).order_by(PayrollDisbursement.id))).all())
    for payment in payments:
        if payment.cancelled_at or payment.reversed_on or not await db.scalar(active_posted_journal_query(company_id=company_id,payroll_disbursement_id=payment.id)):continue
        record=await db.scalar(select(PayrollPaidIncome).where(PayrollPaidIncome.company_id==company_id,PayrollPaidIncome.payroll_disbursement_id==payment.id))
        if record is None:raise PaidIncomeError('Actual prior paid gross/tax allocation missing in recovery lineage')
        body=allocation_from_record(record);native=await db.get(PayrollCalculation,payment.payroll_calculation_id);period=await db.get(PayrollPeriod,native.payroll_period_id)
        await validate_live_paid_income(db,company_id=company_id,calculation=native,period=period,record=record,body=body)
        try:report_month=report_month_for_record(body)
        except PaidIncomeError as exc:report_month=None;issues.append(dict(payment_id=payment.id,reason=str(exc)))
        rows.append(dict(source='payment',source_ids=[payment.id],payment_date=body['payment_date'],reporting_month=report_month,
            gross_paid=body['allocation']['gross'],snapshot_id=record.id,accrual_month=body['accrual_month'],actual_payment_month=body['payment_date'][:7],
            tax_remittance_period=None,component_evidence=body.get('component_evidence'),component_issue=body.get('component_issue'),
            recovery_settlement=body.get('recovery_paid_source',{}).get('result'),status='REVIEW_ONLY',official_generation='BLOCKED',
            classification_reason='Actual earning-source allocation; original withholding chronology is retained separately'))
    for event in events:
        if event.kind!='withholding' or event.disbursement_id is not None:continue
        if await db.scalar(select(Event.id).where(Event.company_id==company_id,Event.reverses_id==event.id)):continue
        if not await db.scalar(active_posted_journal_query(company_id=company_id,journal_entry_id=event.journal_entry_id)):raise PaidIncomeError('Actual zero-cash collection journal missing')
        proof=verify_recovery_paid_math(event.source_snapshot.get('paid_income'),event_source=event.source_snapshot)
        rows.append(dict(source='recovery_zero_cash',source_ids=[event.id],payment_date=event.occurred_on.isoformat(),
            reporting_month=None,gross_paid=proof['result']['allocation']['gross'],accrual_month=proof['accrual_month'],
            actual_payment_month=event.occurred_on.strftime('%Y-%m'),tax_remittance_period=None,component_evidence=proof['component_evidence'],
            component_issue='Zero-cash recovery reporting-period mapping requires independent statutory verification',
            recovery_settlement=proof['result'],status='REVIEW_ONLY',official_generation='BLOCKED'))
        issues.append(dict(recovery_event_id=event.id,reason='Zero-cash earning settlement retained; official reporting-period attribution is not inferred'))
    from app.services.payroll_advance_tax_source_proof import verify_automatic_advance_tax_source_in_db
    for advance in (await db.scalars(select(PayrollAdvance).where(PayrollAdvance.company_id==company_id,
            PayrollAdvance.payroll_period_id==calc.payroll_period_id,PayrollAdvance.employment_contract_id==calc.employment_contract_id))).all():
        jid=await db.scalar(select(JournalEntry.id).where(JournalEntry.company_id==company_id,JournalEntry.payroll_advance_id==advance.id,JournalEntry.reversal_of_id.is_(None)))
        if not jid or not await db.scalar(active_posted_journal_query(company_id=company_id,journal_entry_id=jid)):continue
        proof=await verify_automatic_advance_tax_source_in_db(db,advance)
        rows.append(dict(source='advance',source_ids=[advance.id],payment_date=proof.payment_date,reporting_month=proof.payment_date[:7],gross_paid=format(proof.gross_amount,'.2f')))
    if sum((money(row['gross_paid']) for row in rows),D(0))>money(calc.gross_amount):raise PaidIncomeError('Recovery actual settled gross exceeds earning source')
    totals={}
    for row in rows:
        if row['reporting_month'] is not None:totals[row['reporting_month']]=totals.get(row['reporting_month'],D(0))+money(row['gross_paid'])
    return dict(company_id=company_id,payroll_calculation_id=calc.id,status='INCOMPLETE_SOURCE_DATA' if issues else 'COMPLETE',rows=rows,
        gross_paid_by_month={key:format(value,'.2f') for key,value in sorted(totals.items())},issues=issues,
        budget_remittances_used_as_withholding=False,official_form_approved=False)

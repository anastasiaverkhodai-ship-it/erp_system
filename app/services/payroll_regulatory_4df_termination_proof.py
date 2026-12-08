"""Native proof for Order4 n1784: prior dismissal with actual current payment.

The proof is an in-process read result, never accepted as JSON from a client.
It is not approval of taxpayer identity, income code, or a filed report.
"""
from calendar import monthrange
from dataclasses import dataclass
from datetime import date
from decimal import Decimal as D
from sqlalchemy import select
from app.models.employee import Employee
from app.models.employment_contract import EmploymentContract
from app.models.employment_event import EmploymentEvent
from app.models.payroll import PayrollCalculation
from app.models.payroll_paid_income import PayrollPaidIncome
from app.services.payroll_paid_income_service import read_paid_income, allocation_from_record
from app.services.payroll_tax_policy_correction_source import source_hash, snapshot_row

_TOKEN=object()


class PriorTerminationProofError(ValueError):
    pass


@dataclass(frozen=True)
class Native4DFPriorTerminationProof:
    company_id:int
    employee_id:int
    employment_contract_id:int
    taxpayer_identity:str
    reporting_month:str
    termination_date:date
    gross_paid:D
    termination_event_id:int
    payment_ids:tuple[int,...]
    snapshot_ids:tuple[int,...]
    source_sha256:str
    _native_token:object


def require_prior_termination_proof(proof, *, source_company_id, reporting_month, taxpayer_identity,
                                    termination_date, gross_paid):
    if (type(proof) is not Native4DFPriorTerminationProof or proof._native_token is not _TOKEN
            or type(source_company_id) is not int or proof.company_id!=source_company_id
            or proof.reporting_month!=reporting_month or proof.taxpayer_identity!=taxpayer_identity
            or proof.termination_date!=termination_date or proof.gross_paid!=D(gross_paid)
            or proof.gross_paid<=0):
        raise PriorTerminationProofError('Matching native prior-dismissal/payment proof required')
    return dict(company_id=proof.company_id,employee_id=proof.employee_id,
        employment_contract_id=proof.employment_contract_id,termination_event_id=proof.termination_event_id,
        payment_ids=list(proof.payment_ids),paid_income_snapshot_ids=list(proof.snapshot_ids),
        source_sha256=proof.source_sha256,rule_anchor='Order4:n1784',
        proof_scope='DATED_DISMISSAL_AND_ACTUAL_PAYMENT_ONLY',statutory_mapping_approved=False)


async def load_prior_termination_payment_proof(db, *, company_id, employee_id,
        employment_contract_id, calculation_ids, reporting_month):
    """Verify native event and complete saved gross allocations, without mutation.

    This narrow path accepts prospective payment snapshots only. No fallback to
    legacy net aggregates, advances, inferred gross, or a reversal is used.
    Attribution must be this report month AND actual cash date must be in it.
    """
    try:
        start=date.fromisoformat(reporting_month+'-01')
    except (TypeError,ValueError):
        raise PriorTerminationProofError('Canonical reporting month required') from None
    if start.isoformat()[:7]!=reporting_month or start<date(2026,7,1):
        raise PriorTerminationProofError('July2026-or-later reporting month required')
    end=start.replace(day=monthrange(start.year,start.month)[1])
    if (type(calculation_ids) not in {list,tuple} or not calculation_ids
            or any(type(i) is not int or i<=0 for i in calculation_ids)
            or len(set(calculation_ids))!=len(calculation_ids)):
        raise PriorTerminationProofError('Exact unique payroll source IDs required')
    employee=await db.scalar(select(Employee).where(Employee.company_id==company_id,Employee.id==employee_id))
    contract=await db.scalar(select(EmploymentContract).where(EmploymentContract.company_id==company_id,
        EmploymentContract.id==employment_contract_id,EmploymentContract.employee_id==employee_id))
    if (employee is None or not employee.tax_number or contract is None
            or contract.status!='ended' or contract.end_date is None or contract.end_date>=start):
        raise PriorTerminationProofError('Prior ended employment with native taxpayer identity required')
    events=list((await db.scalars(select(EmploymentEvent).where(EmploymentEvent.company_id==company_id,
        EmploymentEvent.employment_contract_id==contract.id).order_by(EmploymentEvent.id))).all())
    reversed_ids={row.reversal_of_id for row in events if row.event_type=='reversal'}
    ending=[row for row in events if row.event_type=='termination' and row.id not in reversed_ids
        and row.effective_date==contract.end_date]
    if (len(ending)!=1 or not ending[0].order_number.strip()
            or ending[0].after_state.get('end_date')!=contract.end_date.isoformat()
            or ending[0].after_state.get('status')!='ended'):
        raise PriorTerminationProofError('Active documented termination event required')
    event=ending[0]
    calculations=list((await db.scalars(select(PayrollCalculation).where(PayrollCalculation.company_id==company_id,
        PayrollCalculation.id.in_(calculation_ids)).order_by(PayrollCalculation.id))).all())
    if (sorted(row.id for row in calculations)!=sorted(calculation_ids)
            or any(row.employment_contract_id!=contract.id for row in calculations)):
        raise PriorTerminationProofError('Payment payroll source belongs to another employee/contract')
    payments,snapshots,source=[],[],[]
    gross=D('0.00')
    for calc in calculations:
        review=await read_paid_income(db,company_id=company_id,payroll_calculation_id=calc.id)
        if review['status']!='COMPLETE' or review['issues']:
            raise PriorTerminationProofError('Complete native gross-paid attribution required')
        rows=[row for row in review['rows'] if row['reporting_month']==reporting_month]
        if not rows:
            raise PriorTerminationProofError('Every supplied payroll source requires a payment in the report month')
        for row in rows:
            if (row['source']!='payment' or row.get('actual_payment_month')!=reporting_month
                    or not row.get('snapshot_id') or len(row['source_ids'])!=1):
                raise PriorTerminationProofError('Dated native payment snapshot required')
            record=await db.scalar(select(PayrollPaidIncome).where(PayrollPaidIncome.company_id==company_id,
                PayrollPaidIncome.id==row['snapshot_id']))
            if record is None:
                raise PriorTerminationProofError('Native paid-income snapshot missing')
            body=allocation_from_record(record)
            paid_on=date.fromisoformat(body['payment_date'])
            # read_paid_income has already checked source identity, actual
            # posted/non-reversed journal and live statutory amounts/components.
            if (not start<=paid_on<=end or paid_on<=event.effective_date
                    or body['calculation_id']!=calc.id or body['payment_id']!=row['source_ids'][0]
                    or D(body['allocation']['gross'])!=D(row['gross_paid'])
                    or D(body['cash'])<=0 or D(row['gross_paid'])<=0
                    or body['payment_id'] in payments):
                raise PriorTerminationProofError('Payment date, source or gross allocation mismatch')
            payments.append(body['payment_id']);snapshots.append(record.id)
            gross+=D(row['gross_paid'])
            source.append(dict(snapshot_id=record.id,payment_id=body['payment_id'],
                journal_id=body['journal_id'],snapshot_sha256=source_hash(body),
                calculation_id=calc.id,payment_date=body['payment_date'],gross_paid=row['gross_paid']))
    witness=dict(company_id=company_id,employee_id=employee_id,employment_contract_id=contract.id,
        reporting_month=reporting_month,termination_event=snapshot_row(event),
        taxpayer_identity=employee.tax_number,payments=source)
    return Native4DFPriorTerminationProof(company_id,employee_id,contract.id,employee.tax_number,
        reporting_month,event.effective_date,gross,event.id,tuple(sorted(payments)),tuple(sorted(snapshots)),
        source_hash(witness),_TOKEN)

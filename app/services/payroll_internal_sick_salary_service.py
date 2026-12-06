"""Separate internal-job salary average backed by actual reviewed peer cases.

The 31-day check is a conservative supported-range guard, not a new legal cap.
"""
from decimal import Decimal as D
from sqlalchemy import select
from app.models.employment_contract import EmploymentContract
from app.models.leave_request import LeaveRequest
from app.models.payroll_insurance_evidence import PayrollInsuranceEvidence
from app.models.payroll_sick_leave import PayrollSickLeaveCalculation
from app.services.payroll_sick_revision_service import current_sick_calculation_filter
from app.services.payroll_sick_allocation import maximum_contribution_base
from app.services.payroll_sick_leave_service import PayrollSickLeaveDerivationError


def validate_internal_salary_snapshot(snapshot, *, basis, contract_id, case_start):
    try:
        own=D(basis['eligible_earnings'])/D(basis['eligible_days'])
        maximum=maximum_contribution_base(basis['limit_reference_end'])
        if (snapshot['scope']!='same_company_reviewed_case_averages'
            or snapshot['contract_id']!=contract_id or snapshot['case_start']!=case_start.isoformat()
            or D(snapshot['own_average'])!=own or D(snapshot['maximum'])!=maximum):
            raise ValueError()
        rows=snapshot['other_jobs'];seen=set();sources=set();other=D(0)
        if not isinstance(rows,list) or not rows:
            raise ValueError()
        for row in rows:
            for key in ('contract_id','calculation_id','revision','insurance_evidence_id'):
                if type(row[key]) is not int or row[key]<=0:
                    raise ValueError()
            if row['contract_id']==contract_id or row['contract_id'] in seen or row['calculation_id'] in sources:
                raise ValueError()
            average=D(row['eligible_earnings'])/D(row['eligible_days'])
            if not average.is_finite() or average<0 or D(row['eligible_days'])<=0:
                raise ValueError()
            seen.add(row['contract_id']);sources.add(row['calculation_id']);other+=average
        if D(snapshot['combined_average'])!=own+other or (own+other)*31>maximum:
            raise ValueError()
    except (KeyError,TypeError,ValueError,ArithmeticError):
        raise PayrollSickLeaveDerivationError('Invalid or unsupported internal salary-average evidence')
    return snapshot


async def internal_salary_basis(db, *, company_id, contract, basis, case_start, benefit_case, rule_code):
    peers=list((await db.scalars(select(EmploymentContract).where(
        EmploymentContract.company_id==company_id,EmploymentContract.employee_id==contract.employee_id,
        EmploymentContract.id!=contract.id,EmploymentContract.status!='cancelled',
        EmploymentContract.start_date<=case_start,
        EmploymentContract.end_date.is_(None)|(EmploymentContract.end_date>=case_start)))).all())
    if not peers or sum(p.employment_kind=='primary' for p in peers)!=1 or any(p.employment_kind not in {'primary','internal_secondary'} for p in peers):
        raise PayrollSickLeaveDerivationError('Internal salary replacement requires complete primary employment')
    peer_ids={p.id for p in peers}
    records=(await db.execute(select(PayrollSickLeaveCalculation,PayrollInsuranceEvidence,LeaveRequest)
        .join(PayrollInsuranceEvidence,(PayrollInsuranceEvidence.company_id==PayrollSickLeaveCalculation.company_id)&
            (PayrollInsuranceEvidence.id==PayrollSickLeaveCalculation.insurance_evidence_id))
        .join(LeaveRequest,(LeaveRequest.company_id==PayrollSickLeaveCalculation.company_id)&
            (LeaveRequest.id==PayrollSickLeaveCalculation.leave_request_id))
        .where(PayrollSickLeaveCalculation.company_id==company_id,
            PayrollSickLeaveCalculation.employment_contract_id.in_(peer_ids),current_sick_calculation_filter(),
            PayrollInsuranceEvidence.employee_id==contract.employee_id,PayrollInsuranceEvidence.case_start==case_start,
            PayrollInsuranceEvidence.status=='verified',LeaveRequest.status=='approved',LeaveRequest.start_date==case_start)
        .order_by(PayrollSickLeaveCalculation.employment_contract_id))).all()
    if len(records)!=len(peers) or {c.employment_contract_id for c,_,_ in records}!=peer_ids:
        raise PayrollSickLeaveDerivationError('Each other internal job requires its calculated reviewed initial case')
    rows=[]
    for calc,evidence,leave in records:
        if calc.rule_code!=rule_code or calc.benefit_case_code!=benefit_case or not calc.insurance_assessment:
            raise PayrollSickLeaveDerivationError('Other internal job has incompatible insurance-case evidence')
        if calc.eligible_days<=0 or calc.eligible_earnings<0:
            raise PayrollSickLeaveDerivationError('Other internal job has invalid average basis')
        rows.append(dict(contract_id=calc.employment_contract_id,calculation_id=calc.id,revision=calc.revision,
            insurance_evidence_id=evidence.id,eligible_earnings=str(calc.eligible_earnings),eligible_days=str(calc.eligible_days)))
    own=D(basis['eligible_earnings'])/D(basis['eligible_days'])
    snapshot=dict(scope='same_company_reviewed_case_averages',contract_id=contract.id,case_start=case_start.isoformat(),
        own_average=str(own),combined_average=str(own+sum((D(x['eligible_earnings'])/D(x['eligible_days']) for x in rows),D(0))),
        maximum=str(maximum_contribution_base(basis['limit_reference_end'])),other_jobs=rows)
    return validate_internal_salary_snapshot(snapshot,basis=basis,contract_id=contract.id,case_start=case_start)

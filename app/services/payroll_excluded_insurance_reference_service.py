"""Salary replacement only after complete dated absence and earnings checks."""
from datetime import date, timedelta
from decimal import Decimal as D
from sqlalchemy import select
from app.models.employment_contract import EmploymentContract
from app.models.leave_request import LeaveRequest
from app.schemas.payroll_excluded_insurance_reference import ExcludedInsuranceReference
from app.services.payroll_insurance_evidence_service import PayrollInsuranceEvidenceError

def reference_window(contract, case_start):
    first=contract.start_date
    if first.day!=1:
        first=(first.replace(day=28)+timedelta(days=4)).replace(day=1)
    return max(first,date(case_start.year-1,case_start.month,1)),case_start.replace(day=1)-timedelta(days=1)

async def validate_excluded_reference(db, *, company_id, employee_id, case_start, packet):
    packet=ExcludedInsuranceReference.model_validate(packet)
    contract=await db.scalar(select(EmploymentContract).where(EmploymentContract.company_id==company_id,
        EmploymentContract.id==packet.employment_contract_id))
    if contract is None or contract.employee_id!=employee_id or contract.status=='cancelled' or (contract.end_date and contract.end_date<case_start):
        raise PayrollInsuranceEvidenceError('Excluded reference belongs to another or inactive employment')
    if (packet.start,packet.end)!=reference_window(contract,case_start):
        raise PayrollInsuranceEvidenceError('Excluded reference must cover all applicable completed months')
    from app.services.payroll_insurance_absence_validation import validate_documented_absences
    await validate_documented_absences(db,company_id=company_id,contract_id=contract.id,
        start=packet.start,end=packet.end,exclusions=packet.exclusions,fully_excluded=True)
    return packet

async def excluded_reference_basis(db, *, evidence, contract, leave):
    packet=await validate_excluded_reference(db,company_id=evidence.company_id,employee_id=evidence.employee_id,
        case_start=evidence.case_start,packet=evidence.excluded_reference)
    if packet.employment_contract_id!=contract.id:
        raise PayrollInsuranceEvidenceError('Excluded reference belongs to another calculation contract')
    from app.services.payroll_average_history_service import derive_leave_average_history
    history=await derive_leave_average_history(db,company_id=evidence.company_id,leave_request_id=leave.id,
        _leave_override=leave,_allow_empty_sick=True,_insurance_exclusions=packet.exclusions)
    if (history['reference_period_start'],history['reference_period_end'])!=(packet.start,packet.end) or history['eligible_days']!=0 or history['eligible_earnings']!=0:
        raise PayrollInsuranceEvidenceError('Documented exclusions conflict with actual earnings or eligible days')
    from app.services.payroll_sick_first_day_service import first_day_salary_basis
    basis=await first_day_salary_basis(db,company_id=evidence.company_id,contract=contract,
        case_start=evidence.case_start,limited=evidence.recent_service_months<6,
        _documented_empty_reference=(packet.start,packet.end),_completed_reference=True,
        _minimum_wage_evidence=evidence if evidence.minimum_salary is not None else None)
    basis['sources'].extend(history['sources'])
    return basis

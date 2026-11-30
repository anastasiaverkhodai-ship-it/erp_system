"""Case-specific Law 1105 art.15/17 checks before using reviewed care evidence."""
from sqlalchemy import select
from app.models.employment_contract import EmploymentContract
from app.models.leave_request import LeaveRequest
from app.schemas.payroll_sick_care_evidence import SickChildCareEvidence
from app.services.payroll_sick_leave_service import PayrollSickLeaveDerivationError

CHILD_CARE_CASE_CODES = {
    'child_outpatient': 'CHILD_OUTPATIENT_CARE',
    'child_inpatient': 'CHILD_INPATIENT_CARE',
    'child_family': 'CHILD_FAMILY_CARE',
    'usual_carer_ill': 'USUAL_CHILD_CARER_ILL',
    'child_rehabilitation': 'CHILD_REHABILITATION_CARE',
    'child_sanatorium': 'CHILD_SANATORIUM_CARE',
}


async def validate_child_care(db, *, company_id, evidence, leave):
    if evidence.child_care is None:
        return None
    try:
        care = SickChildCareEvidence.model_validate(evidence.child_care)
    except ValueError as exc:
        raise PayrollSickLeaveDerivationError('Invalid reviewed child-care evidence') from exc
    if care.care_start != evidence.case_start or not care.care_start <= leave.start_date <= leave.end_date <= care.care_end:
        raise PayrollSickLeaveDerivationError('Sick certificate is outside the reviewed child-care interval')
    # Unknown leave categories cannot establish eligibility. Require resolving
    # the overlap, rather than paying during a potentially excluded leave.
    conflict = await db.scalar(select(LeaveRequest.id).join(
        EmploymentContract,
        (EmploymentContract.company_id == LeaveRequest.company_id)
        & (EmploymentContract.id == LeaveRequest.employment_contract_id),
    ).where(
        LeaveRequest.company_id == company_id,
        EmploymentContract.employee_id == evidence.employee_id,
        LeaveRequest.id != leave.id,
        LeaveRequest.status == 'approved',
        LeaveRequest.leave_type != 'sick',
        LeaveRequest.start_date <= leave.end_date,
        LeaveRequest.end_date >= leave.start_date,
    ).limit(1))
    if conflict is not None:
        raise PayrollSickLeaveDerivationError('Child-care payment requires resolving overlapping non-sick leave')
    return care

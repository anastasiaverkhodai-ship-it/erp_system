"""Bind documented Procedure 1266 exclusions to scoped approved ERP absences."""
from datetime import timedelta
from sqlalchemy import select
from app.models.leave_request import LeaveRequest
from app.services.payroll_insurance_evidence_service import PayrollInsuranceEvidenceError

REASONS={
    'sick':{'temporary_incapacity'},
    'unpaid':{'unpaid_leave'},
    'social':{'maternity_leave','childcare_leave_under3_or_medical_under6'},
    'other':{'employment_suspension_martial_law','military_service_without_average_pay'},
}

async def validate_documented_absences(db, *, company_id, contract_id, start, end, exclusions, fully_excluded=False):
    leaves=list((await db.scalars(select(LeaveRequest).where(LeaveRequest.company_id==company_id,
        LeaveRequest.employment_contract_id==contract_id,LeaveRequest.status=='approved',
        LeaveRequest.start_date<=end,LeaveRequest.end_date>=start))).all())
    by_id={leave.id:leave for leave in leaves}
    for item in exclusions:
        identifier=item.leave_request_id
        if identifier is None:
            continue
        leave=by_id.get(identifier)
        if (leave is None or item.reason not in REASONS.get(leave.leave_type,set())
                or not leave.start_date<=item.start<=item.end<=leave.end_date):
            raise PayrollInsuranceEvidenceError('Exclusion link does not identify a matching approved scoped absence')
    for leave in leaves:
        allowed=REASONS.get(leave.leave_type,set())
        day=max(start,leave.start_date)
        while day<=min(end,leave.end_date):
            covering=[item for item in exclusions if item.start<=day<=item.end]
            if len({item.reason for item in covering})>1:
                raise PayrollInsuranceEvidenceError('Conflicting documented exclusion reasons for one calendar day')
            if not allowed:
                if covering or fully_excluded:
                    raise PayrollInsuranceEvidenceError('Paid or unclassified absence cannot be excluded from insurance history')
            else:
                matching=[item for item in covering if item.reason in allowed and
                    (item.leave_request_id==leave.id or (item.leave_request_id is None and leave.leave_type in {'sick','unpaid'}))]
                if not matching or any(item.reason not in allowed for item in covering):
                    raise PayrollInsuranceEvidenceError('Approved absence is missing matching documented exclusions')
            day+=timedelta(days=1)
    return leaves

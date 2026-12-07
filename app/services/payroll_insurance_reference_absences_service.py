"""Validate complete reference scope without replacing actual payroll earnings."""
from sqlalchemy import select
from app.models.employment_contract import EmploymentContract
from app.schemas.payroll_insurance_reference_absences import InsuranceReferenceAbsences
from app.services.payroll_excluded_insurance_reference_service import reference_window
from app.services.payroll_insurance_absence_validation import validate_documented_absences
from app.services.payroll_insurance_evidence_service import PayrollInsuranceEvidenceError

async def validate_reference_absences(db, *, company_id, employee_id, case_start, packet):
    packet=InsuranceReferenceAbsences.model_validate(packet)
    contract=await db.scalar(select(EmploymentContract).where(EmploymentContract.company_id==company_id,
        EmploymentContract.id==packet.employment_contract_id))
    if contract is None or contract.employee_id!=employee_id or contract.status=='cancelled' or (contract.end_date and contract.end_date<case_start):
        raise PayrollInsuranceEvidenceError('Reference absences belong to another or inactive employment')
    if (packet.start,packet.end)!=reference_window(contract,case_start):
        raise PayrollInsuranceEvidenceError('Reference absence scope must cover all applicable completed months')
    await validate_documented_absences(db,company_id=company_id,contract_id=contract.id,
        start=packet.start,end=packet.end,exclusions=packet.exclusions)
    return packet

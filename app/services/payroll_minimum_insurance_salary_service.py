"""Procedure 1266 p5/p28: minimum wage only with reviewed company evidence."""
from decimal import Decimal as D, ROUND_HALF_UP
from sqlalchemy import select,or_
from app.models.employment_contract import EmploymentContract
from app.models.employee_salary_rate import EmployeeSalaryRate
from app.schemas.payroll_minimum_insurance_salary import MinimumInsuranceSalary
from app.services.payroll_insurance_evidence_service import PayrollInsuranceEvidenceError
from app.services.employment_event_service import employment_state_on

async def validate_minimum_salary(db, *, company_id, employee_id, case_start, packet):
    packet=MinimumInsuranceSalary.model_validate(packet)
    contract=await db.scalar(select(EmploymentContract).where(EmploymentContract.company_id==company_id,
        EmploymentContract.id==packet.employment_contract_id))
    if contract is None or contract.employee_id!=employee_id or contract.status=='cancelled':
        raise PayrollInsuranceEvidenceError('Minimum salary proof belongs to another or inactive contract')
    if case_start.year!=2026 or packet.effective_from>case_start or (packet.effective_to and packet.effective_to<case_start):
        raise PayrollInsuranceEvidenceError('Minimum salary proof or rule does not cover the insurance date')
    state=await employment_state_on(db,company_id=company_id,contract_id=contract.id,on_date=case_start)
    arrangement=state['terms']['work_arrangement']
    if not state['employed'] or arrangement not in {'full_time','part_time'}:
        raise PayrollInsuranceEvidenceError('Minimum salary requires documented active work arrangement')
    if (arrangement=='full_time' and packet.work_fraction!=1) or (arrangement=='part_time' and packet.work_fraction>=1):
        raise PayrollInsuranceEvidenceError('Documented work fraction conflicts with employment terms')
    rate=await db.scalar(select(EmployeeSalaryRate.id).where(EmployeeSalaryRate.company_id==company_id,
        EmployeeSalaryRate.employment_contract_id==contract.id,EmployeeSalaryRate.effective_from<=case_start,
        or_(EmployeeSalaryRate.effective_to.is_(None),EmployeeSalaryRate.effective_to>=case_start)))
    if rate is not None:
        raise PayrollInsuranceEvidenceError('An established salary rate cannot be replaced by minimum-wage evidence')
    return packet

async def reviewed_minimum_salary(db, *, evidence, contract, case_start):
    if evidence is None or evidence.status!='verified' or evidence.case_start!=case_start or evidence.minimum_salary is None:
        raise PayrollInsuranceEvidenceError('Verified proof that the salary rate is not established is required')
    packet=await validate_minimum_salary(db,company_id=evidence.company_id,employee_id=evidence.employee_id,
        case_start=case_start,packet=evidence.minimum_salary)
    if packet.employment_contract_id!=contract.id:
        raise PayrollInsuranceEvidenceError('Minimum salary proof belongs to another calculation contract')
    # Budget 2026 art.8, already retained in the normative evidence package.
    amount=(D('8647')*packet.work_fraction).quantize(D('.01'),rounding=ROUND_HALF_UP)
    return amount,evidence.id

"""Evidence records retain the original document and an independent review."""
import hashlib
from datetime import datetime, timezone
from zoneinfo import ZoneInfo
from sqlalchemy import select
from app.models.employee import Employee
from app.models.payroll_insurance_evidence import PayrollInsuranceEvidence
from app.services.payroll_mutation_guard import serialized_payroll_mutation


class PayrollInsuranceEvidenceError(ValueError):
    pass


class PayrollInsuranceEvidenceNotFoundError(PayrollInsuranceEvidenceError):
    pass


async def get_insurance_evidence(db, *, company_id, evidence_id, lock=False):
    query = select(PayrollInsuranceEvidence).where(
        PayrollInsuranceEvidence.company_id == company_id, PayrollInsuranceEvidence.id == evidence_id)
    if lock:
        query = query.with_for_update().execution_options(populate_existing=True)
    row = await db.scalar(query)
    if row is None:
        raise PayrollInsuranceEvidenceNotFoundError('Insurance evidence not found')
    return row


@serialized_payroll_mutation(PayrollInsuranceEvidenceError)
async def create_insurance_evidence(db, *, company_id, data, created_by):
    # Keep pre-extension request fingerprints byte-for-byte stable.
    excluded = {name for name in ('child_care','external_employment','short_earnings','excluded_reference','minimum_salary','reference_absences') if getattr(data,name) is None}
    fingerprint = hashlib.sha256(data.model_dump_json(exclude=excluded).encode()).hexdigest()
    previous = await db.scalar(select(PayrollInsuranceEvidence).where(
        PayrollInsuranceEvidence.company_id == company_id, PayrollInsuranceEvidence.request_key == data.request_key))
    if previous:
        if previous.request_fingerprint != fingerprint:
            raise PayrollInsuranceEvidenceError('Request key has different insurance evidence')
        return previous
    if not await db.scalar(select(Employee.id).where(Employee.company_id == company_id, Employee.id == data.employee_id)):
        raise PayrollInsuranceEvidenceNotFoundError('Employee not found in this company')
    today = datetime.now(ZoneInfo('Europe/Kyiv')).date()
    if data.case_start > today or data.issued_on > today:
        raise PayrollInsuranceEvidenceError('Insurance case and evidence issue date cannot be in the future')
    if data.external_employment is not None:
        from app.services.payroll_external_insurance_service import validate_external_packet
        await validate_external_packet(db,company_id=company_id,employee_id=data.employee_id,
            case_start=data.case_start,packet=data.external_employment)
    if data.short_earnings is not None:
        from app.services.payroll_short_insurance_earnings_service import validate_short_packet
        await validate_short_packet(db,company_id=company_id,employee_id=data.employee_id,
            case_start=data.case_start,packet=data.short_earnings)
    if data.excluded_reference is not None:
        from app.services.payroll_excluded_insurance_reference_service import validate_excluded_reference
        await validate_excluded_reference(db,company_id=company_id,employee_id=data.employee_id,
            case_start=data.case_start,packet=data.excluded_reference)
    if data.minimum_salary is not None:
        from app.services.payroll_minimum_insurance_salary_service import validate_minimum_salary
        await validate_minimum_salary(db,company_id=company_id,employee_id=data.employee_id,case_start=data.case_start,packet=data.minimum_salary)
    if data.reference_absences is not None:
        from app.services.payroll_insurance_reference_absences_service import validate_reference_absences
        await validate_reference_absences(db,company_id=company_id,employee_id=data.employee_id,case_start=data.case_start,packet=data.reference_absences)
    values = data.model_dump()
    if data.reference_absences is not None:
        values['reference_absences']=data.reference_absences.model_dump(mode='json')
    if data.minimum_salary is not None:
        values['minimum_salary']=data.minimum_salary.model_dump(mode='json')
    if data.excluded_reference is not None:
        values['excluded_reference'] = data.excluded_reference.model_dump(mode='json')
    if data.child_care is not None:
        values['child_care'] = data.child_care.model_dump(mode='json')
    if data.external_employment is not None:
        values['external_employment'] = data.external_employment.model_dump(mode='json')
    if data.short_earnings is not None:
        values['short_earnings'] = data.short_earnings.model_dump(mode='json')
    row = PayrollInsuranceEvidence(company_id=company_id, **values,
        request_fingerprint=fingerprint, created_by=created_by, status='pending')
    db.add(row)
    await db.flush()
    if row.short_earnings is not None:
        from app.services.payroll_short_insurance_earnings_service import persist_short_rows
        await persist_short_rows(db,evidence=row)
    return row


@serialized_payroll_mutation(PayrollInsuranceEvidenceError)
async def review_insurance_evidence(db, *, company_id, evidence_id, reviewed_by, approved):
    row = await get_insurance_evidence(db, company_id=company_id, evidence_id=evidence_id, lock=True)
    if row.status != 'pending':
        raise PayrollInsuranceEvidenceError('Insurance evidence has already been reviewed')
    if reviewed_by == row.created_by:
        raise PayrollInsuranceEvidenceError('Insurance evidence requires an independent reviewer')
    if approved and (row.child_care is not None or row.external_employment is not None or row.short_earnings is not None or row.excluded_reference is not None or row.minimum_salary is not None or row.reference_absences is not None):
        from app.schemas.payroll_insurance_evidence import InsuranceEvidenceCreate
        InsuranceEvidenceCreate.model_validate({
            name: getattr(row, name) for name in InsuranceEvidenceCreate.model_fields
        })
    if approved and row.external_employment is not None:
        from app.services.payroll_external_insurance_service import validate_external_packet
        await validate_external_packet(db,company_id=company_id,employee_id=row.employee_id,
            case_start=row.case_start,packet=row.external_employment)
    if approved and row.short_earnings is not None:
        from app.services.payroll_short_insurance_earnings_service import verified_short_rows
        await verified_short_rows(db,evidence=row)
    if approved and row.excluded_reference is not None:
        from app.services.payroll_excluded_insurance_reference_service import validate_excluded_reference
        await validate_excluded_reference(db,company_id=company_id,employee_id=row.employee_id,
            case_start=row.case_start,packet=row.excluded_reference)
    if approved and row.minimum_salary is not None:
        from app.services.payroll_minimum_insurance_salary_service import validate_minimum_salary
        await validate_minimum_salary(db,company_id=company_id,employee_id=row.employee_id,case_start=row.case_start,packet=row.minimum_salary)
    if approved and row.reference_absences is not None:
        from app.services.payroll_insurance_reference_absences_service import validate_reference_absences
        await validate_reference_absences(db,company_id=company_id,employee_id=row.employee_id,case_start=row.case_start,packet=row.reference_absences)
    row.status = 'verified' if approved else 'rejected'
    row.reviewed_by = reviewed_by
    row.reviewed_at = datetime.now(timezone.utc)
    await db.flush()
    return row

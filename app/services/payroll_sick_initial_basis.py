"""Derive a single reviewed contract basis without creating a payable result."""
from app.services.payroll_average_history_service import derive_leave_average_history
from app.services.payroll_insurance_evidence_service import PayrollInsuranceEvidenceError

async def initial_sick_basis(db, *, company_id, contract, leave, evidence, _verified_percent=100):
    limited=evidence.recent_service_months<6
    if evidence.excluded_reference is not None:
        from app.services.payroll_excluded_insurance_reference_service import excluded_reference_basis
        basis=await excluded_reference_basis(db,evidence=evidence,contract=contract,leave=leave)
    elif evidence.short_earnings is not None:
        from app.services.payroll_short_insurance_earnings_service import short_earnings_basis
        basis = await short_earnings_basis(db,evidence=evidence,contract=contract)
    elif evidence.case_start == contract.start_date:
        from app.services.payroll_sick_first_day_service import first_day_salary_basis
        basis = await first_day_salary_basis(db, company_id=company_id, contract=contract,
            case_start=evidence.case_start, limited=limited, _verified_percent=_verified_percent,
            _minimum_wage_evidence=evidence if evidence.minimum_salary is not None else None)
    else:
        exclusions=()
        if evidence.reference_absences is not None:
            from app.services.payroll_insurance_reference_absences_service import validate_reference_absences
            packet=await validate_reference_absences(db,company_id=company_id,employee_id=evidence.employee_id,
                case_start=evidence.case_start,packet=evidence.reference_absences)
            if packet.employment_contract_id!=contract.id:
                raise PayrollInsuranceEvidenceError('Reference absences belong to another calculation contract')
            exclusions=packet.exclusions
        basis = await derive_leave_average_history(db,company_id=company_id,leave_request_id=leave.id,_leave_override=leave,
            _insurance_exclusions=exclusions)
    return basis


def cap_sick_reference_basis(basis):
    """Apply the same existing per-month USC ceiling before peer snapshots."""
    from decimal import Decimal as D
    from app.services.payroll_sick_allocation import maximum_contribution_base
    # Imported sick earnings are explicitly attributed contribution-bearing
    # earnings. Enforce each month's statutory base before averaging.
    for source in basis['sources']:
        maximum = maximum_contribution_base(source['source_period_end'])
        if D(source['earnings_amount']) > maximum:
            source['earnings_amount'] = maximum
            source['source_reference'] = ('USC maximum applied; ' + (source.get('source_reference') or ''))[:255]
    basis['eligible_earnings'] = sum((D(s['earnings_amount']) for s in basis['sources']), D(0))
    return basis

"""Reconstruct an actual old native employee decision, never a caller subset.

This verifies the frozen old source before a new contract expands the month.
It neither creates a PSP decision nor grants permission to write an old scope.
"""
from sqlalchemy import select
from app.models.employment_contract import EmploymentContract
from app.models.payroll import PayrollCalculation,PayrollCalculationLine,PayrollPeriod
from app.models.payroll_psp import PayrollPSPMonthlyDecision as Decision,PayrollCalculationPSPBinding as Binding
from app.models.payroll_statutory import PayrollStatutoryResult as Result,PayrollStatutoryResultLine as Line,PayrollDatedStatutorySeal as Seal,PayrollStatutoryLineSource as Source
from app.services.payroll_revision_service import require_current_calculation
from app.services.payroll_tax_policy_correction_source import (canonical,source_hash,snapshot_row,
    plan_proof,verify_statutory_reconstruction,verify_dated_source_membership)
from app.services.payroll_employment_expansion_fresh import EmploymentExpansionError as Error


async def replay_retained_employee_decision(db,*,company_id,calculation_id):
    """The only selector is a current native calculation; its DB binding owns IDs."""
    anchor=await db.scalar(select(PayrollCalculation).where(PayrollCalculation.company_id==company_id,
        PayrollCalculation.id==calculation_id).execution_options(populate_existing=True))
    if anchor is None:raise Error('Retained payroll calculation not found')
    await require_current_calculation(db,calculation=anchor,error_type=Error)
    binding=await db.scalar(select(Binding).where(Binding.company_id==company_id,
        Binding.calculation_id==anchor.id).execution_options(populate_existing=True))
    decision=None if binding is None else await db.scalar(select(Decision).where(Decision.company_id==company_id,
        Decision.id==binding.decision_id).execution_options(populate_existing=True))
    if (decision is None or decision.source_scope_sha256!=source_hash(decision.source_snapshot)
            or decision.decision_sha256!=source_hash(decision.decision)
            or decision.payroll_period_id!=anchor.payroll_period_id):
        raise Error('Actual retained native PSP decision and exact hashes required')
    source=decision.source_snapshot
    ids=source.get('calculation_ids')
    if (source.get('schema')!='payroll-psp-month-source-v1' or type(ids) is not list
            or not ids or any(type(i) is not int or i<=0 for i in ids) or ids!=sorted(set(ids))
            or anchor.id not in ids or source.get('company_id')!=company_id
            or source.get('employee_id')!=decision.employee_id or source.get('payroll_period_id')!=decision.payroll_period_id):
        raise Error('Retained employee-month source identity mismatch')
    bindings=list((await db.scalars(select(Binding).where(Binding.company_id==company_id,
        Binding.decision_id==decision.id).order_by(Binding.calculation_id))).all())
    if [row.calculation_id for row in bindings]!=ids:
        raise Error('Retained native decision binding membership is incomplete')
    period=await db.get(PayrollPeriod,anchor.payroll_period_id,populate_existing=True)
    if period is None or snapshot_row(period)!=source.get('period'):
        raise Error('Retained native payroll period changed')
    if source.get('income_month')!=period.start_date.isoformat() or decision.income_month!=period.start_date:
        raise Error('Retained payroll calendar month mismatch')
    calculations=list((await db.scalars(select(PayrollCalculation).where(PayrollCalculation.company_id==company_id,
        PayrollCalculation.id.in_(ids)).order_by(PayrollCalculation.id).execution_options(populate_existing=True))).all())
    stored={row['id']:row for row in source.get('calculations',[])}
    if sorted(stored)!=ids or len(source.get('calculations',[]))!=len(ids) or [row.id for row in calculations]!=ids:
        raise Error('Retained native calculation membership mismatch')
    contract_ids=sorted({row.employment_contract_id for row in calculations})
    contracts=list((await db.scalars(select(EmploymentContract).where(EmploymentContract.company_id==company_id,
        EmploymentContract.id.in_(contract_ids)).order_by(EmploymentContract.id)
        .execution_options(populate_existing=True))).all())
    frozen_contracts={row['id']:row for row in source.get('contracts',[])}
    if (sorted(frozen_contracts)!=contract_ids or len(source.get('contracts',[]))!=len(contract_ids)
            or len(contracts)!=len(calculations) or any(row.employee_id!=decision.employee_id for row in contracts)):
        raise Error('Retained native contract scope ownership differs')
    from app.services.payroll_retained_employment_state import load_retained_employment_state
    states=[await load_retained_employment_state(db,frozen=frozen_contracts[row.id],current=row,
        period_end=period.end_date) for row in contracts]
    retained_contracts=[row[0] for row in states]
    from app.services.payroll_tax_policy_correction_context import calculation_tax_policy_scope
    native_lines={}
    for calc in calculations:
        await require_current_calculation(db,calculation=calc,error_type=Error)
        old=stored[calc.id]
        scope=await calculation_tax_policy_scope(db,company_id=company_id,calculation_id=calc.id)
        lines=list((await db.scalars(select(PayrollCalculationLine).where(PayrollCalculationLine.company_id==company_id,
            PayrollCalculationLine.payroll_calculation_id==calc.id).order_by(PayrollCalculationLine.line_no)
            .execution_options(populate_existing=True))).all())
        if (snapshot_row(calc)!={key:value for key,value in old.items() if key not in {'earning_lines','tax_policy_scope_id'}}
                or [snapshot_row(row) for row in lines]!=old.get('earning_lines')
                or old.get('tax_policy_scope_id')!=(scope.id if scope else None)):
            raise Error('Retained immutable earnings or reviewed tax scope changed')
        native_lines[calc.id]=lines
    # The same dated engine consumes the actual old complete decision scope.
    # No exposed subset, alternate entitlement, or caller monetary override.
    from app.services.payroll_dated_employee_statutory import _dated_employee_plan_for_scope
    ordered,plans=await _dated_employee_plan_for_scope(db,company_id=company_id,period=period,
        contract=next(row for row in retained_contracts if row.id==anchor.employment_contract_id),
        contracts=retained_contracts,calculations=calculations,psp_entitlement=decision.decision['entitlement'])
    witnesses=[]
    for calc in calculations:
        result=await db.scalar(select(Result).where(Result.company_id==company_id,Result.payroll_calculation_id==calc.id)
            .execution_options(populate_existing=True))
        seal=None if result is None else await db.scalar(select(Seal).where(Seal.company_id==company_id,
            Seal.payroll_statutory_result_id==result.id))
        if result is None or seal is None:
            raise Error('Retained native result must have its immutable dated seal')
        lines=list((await db.scalars(select(Line).where(Line.company_id==company_id,
            Line.payroll_statutory_result_id==result.id).order_by(Line.id).execution_options(populate_existing=True))).all())
        if any(row.source_psp_decision_id!=decision.id for row in lines if row.component=='personal_income_tax'):
            raise Error('Retained PIT line belongs to another employee decision')
        sources=list((await db.scalars(select(Source).where(Source.company_id==company_id,
            Source.statutory_line_id.in_([row.id for row in lines])).order_by(Source.id))).all())
        proof=plan_proof(plans[calc.id])
        verify_statutory_reconstruction(lines,proof)
        verify_dated_source_membership(lines,[snapshot_row(row) for row in sources],proof)
        witnesses.append(dict(calculation_id=calc.id,statutory=dict(header=snapshot_row(result),
            lines=[snapshot_row(row) for row in lines],sources=[snapshot_row(row) for row in sources],seal=snapshot_row(seal)),
            reconstructed_plan=proof,retained_employment_state=next(item[1] for item in states
                if item[0].id==calc.employment_contract_id)))
    return calculations,period,decision,canonical(witnesses)

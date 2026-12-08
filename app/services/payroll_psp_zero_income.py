"""Accept absent tax lines only for an immutable, source-proven empty earning."""
from sqlalchemy import select
from app.models.payroll import PayrollCalculationLine
from app.models.payroll_statutory import PayrollDatedStatutorySeal
from app.services.payroll_psp_monthly_service import calculation_psp_decision
from app.services.payroll_tax_policy_correction_source import snapshot_row


async def is_proven_zero_statutory_result(db, *, company_id, calculation, statutory):
    if (calculation.company_id != company_id or statutory.company_id != company_id
            or statutory.payroll_calculation_id != calculation.id
            or calculation.currency_code != statutory.currency_code
            or calculation.currency_code != 'UAH'
            or any(value != 0 for value in (calculation.gross_amount, statutory.gross_amount,
                statutory.employee_withholding_amount, statutory.employer_contribution_amount, statutory.net_amount))):
        return False
    binding, decision = await calculation_psp_decision(db, company_id=company_id, calculation_id=calculation.id)
    if binding is None or decision is None:
        return False
    members=[row for row in decision.source_snapshot.get('calculations',[]) if row.get('id')==calculation.id]
    if len(members)!=1 or members[0].get('earning_lines')!=[]:
        return False
    if any(members[0].get(key)!=value for key,value in snapshot_row(calculation).items()):
        return False
    if (any(row.get('calculation_id')==calculation.id for row in decision.source_snapshot.get('incomes',[]))
            or any(row.get('calculation_id')==calculation.id for row in decision.decision.get('allocations',[]))):
        return False
    if await db.scalar(select(PayrollCalculationLine.id).where(PayrollCalculationLine.company_id==company_id,
            PayrollCalculationLine.payroll_calculation_id==calculation.id).limit(1)) is not None:
        return False
    return await db.scalar(select(PayrollDatedStatutorySeal.payroll_statutory_result_id).where(
        PayrollDatedStatutorySeal.company_id==company_id,
        PayrollDatedStatutorySeal.payroll_statutory_result_id==statutory.id)) is not None

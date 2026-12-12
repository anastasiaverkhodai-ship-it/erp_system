"""Dated employee settlement balances from opening detail, accruals and payouts."""
from datetime import date
from decimal import Decimal
from sqlalchemy import select, and_
from app.models.company import Company
from app.models.employee import Employee
from app.models.employment_contract import EmploymentContract
from app.models.payroll import PayrollCalculation
from app.models.payroll_statutory import PayrollStatutoryResult
from app.models.payroll_disbursement import PayrollDisbursement
from app.models.payroll_opening import PayrollOpeningDebt,PayrollOpeningPackage
from app.models.opening_balance import OpeningBalance
from app.models.journal_entry import JournalEntry
from app.services.payroll_opening_service import PayrollOpeningNotFoundError
from app.services.payroll_deduction_result_service import require_authorized_deduction_result, PayrollDeductionResultConflictError


async def employee_payroll_balance(db, *, company_id:int, employee_id:int, as_of:date):
    await db.scalar(select(Company.id).where(Company.id==company_id).with_for_update(read=True))
    employee=await db.scalar(select(Employee.id).where(Employee.company_id==company_id,Employee.id==employee_id))
    if employee is None: raise PayrollOpeningNotFoundError('Employee not found')
    currencies={}
    issues=[]
    def totals(currency):
        return currencies.setdefault(currency,dict(currency_code=currency,opening_amount=Decimal(0),
            accrued_net=Decimal(0),paid_net=Decimal(0)))
    openings=(await db.execute(select(PayrollOpeningDebt,JournalEntry.status)
        .join(PayrollOpeningPackage,and_(PayrollOpeningPackage.company_id==company_id,PayrollOpeningPackage.id==PayrollOpeningDebt.package_id))
        .join(OpeningBalance,and_(OpeningBalance.company_id==company_id,OpeningBalance.id==PayrollOpeningPackage.opening_balance_id))
        .join(JournalEntry,and_(JournalEntry.company_id==company_id,JournalEntry.id==OpeningBalance.journal_entry_id))
        .where(PayrollOpeningDebt.company_id==company_id,PayrollOpeningDebt.employee_id==employee_id,
               PayrollOpeningDebt.as_of<=as_of))).all()
    for debt,status in openings:
        totals(debt.currency_code)['opening_amount']+=debt.net_amount
        if status!='posted': issues.append('opening_journal_not_active')
    accruals=(await db.execute(select(JournalEntry,PayrollStatutoryResult)
        .join(PayrollCalculation,and_(PayrollCalculation.company_id==company_id,PayrollCalculation.id==JournalEntry.payroll_calculation_id))
        .join(EmploymentContract,and_(EmploymentContract.company_id==company_id,EmploymentContract.id==PayrollCalculation.employment_contract_id))
        .outerjoin(PayrollStatutoryResult,and_(PayrollStatutoryResult.company_id==company_id,PayrollStatutoryResult.payroll_calculation_id==PayrollCalculation.id))
        .where(JournalEntry.company_id==company_id,EmploymentContract.employee_id==employee_id,
            JournalEntry.status.in_(('posted','reversed')),JournalEntry.entry_date<=as_of))).all()
    from app.models.payroll_sick_correction_application import PayrollSickPayrollRevision
    correction_amounts = dict((await db.execute(select(
        PayrollSickPayrollRevision.journal_entry_id, PayrollSickPayrollRevision.net_delta
    ).where(PayrollSickPayrollRevision.company_id == company_id,
            PayrollSickPayrollRevision.journal_entry_id.in_([journal.id for journal, _ in accruals])))).all())
    for journal,result in accruals:
        if result is None:
            issues.append('posted_accrual_missing_statutory_result')
            continue
        sign=-1 if journal.reversal_of_id is not None else 1
        totals(result.currency_code)['accrued_net']+=sign*correction_amounts.get(journal.id, result.net_amount)
    payouts=(await db.scalars(select(PayrollDisbursement).where(PayrollDisbursement.company_id==company_id,
        PayrollDisbursement.employee_id==employee_id,PayrollDisbursement.confirmed_at.is_not(None),
        PayrollDisbursement.payment_date<=as_of))).all()
    for payout in payouts:
        if payout.reversed_on is None or payout.reversed_on>as_of:
            totals(payout.currency_code)['paid_net']+=payout.amount
    # Journal dates, including reversal dates, preserve historical balances.
    from app.models.payroll_advance import PayrollAdvance
    from app.models.payroll_deduction_result import PayrollDeductionResult
    for model, source_field, amount_field, total_field in (
        (PayrollAdvance, JournalEntry.payroll_advance_id, PayrollAdvance.paid_amount, 'advance_paid'),
        (PayrollDeductionResult, JournalEntry.payroll_deduction_result_id,
         PayrollDeductionResult.deduction_amount, 'deducted_amount'),
    ):
        entries = (await db.execute(select(JournalEntry, model.currency_code, amount_field, model)
            .join(model, and_(model.company_id == company_id, model.id == source_field))
            .join(EmploymentContract, and_(EmploymentContract.company_id == company_id,
                EmploymentContract.id == model.employment_contract_id))
            .where(JournalEntry.company_id == company_id, EmploymentContract.employee_id == employee_id,
                JournalEntry.status.in_(('posted', 'reversed')), JournalEntry.entry_date <= as_of))).all()
        for journal, currency, amount, source in entries:
            target = totals(currency)

            if total_field == 'deducted_amount':
                try:
                    require_authorized_deduction_result(source)
                except PayrollDeductionResultConflictError:
                    # Preserve historical unauthorized deductions before reversal.
                    # A posted reversal resolves the active balance issue only
                    # from its accounting date onward.
                    if journal.reversal_of_id is not None:
                        continue

                    reversal_id = await db.scalar(
                        select(JournalEntry.id).where(
                            JournalEntry.company_id == company_id,
                            JournalEntry.reversal_of_id == journal.id,
                            JournalEntry.status == 'posted',
                            JournalEntry.entry_date <= as_of,
                        ).limit(1)
                    )

                    if reversal_id is None:
                        issues.append('unauthorized_payroll_deduction')

                    continue

            target[total_field] = target.get(total_field, Decimal(0)) + (
                -amount if journal.reversal_of_id is not None else amount)
    from app.services.payroll_deduction_execution_service import withholding_rows
    for batch, line, assessment, journal, reversal in await withholding_rows(db, company_id,
            employee_id=employee_id, as_of=as_of):
        target = totals('UAH')
        target['deducted_amount'] = target.get('deducted_amount', Decimal(0)) + line.amount
    from app.models.payroll_sick_return import PayrollSickReturn
    from app.services.payroll_sick_settlement_service import effective_journal
    returned = (await db.execute(select(PayrollSickReturn.amount, PayrollCalculation.currency_code)
        .join(PayrollCalculation, (PayrollCalculation.company_id==PayrollSickReturn.company_id) &
            (PayrollCalculation.id==PayrollSickReturn.payroll_calculation_id))
        .join(EmploymentContract, (EmploymentContract.company_id==PayrollCalculation.company_id) &
            (EmploymentContract.id==PayrollCalculation.employment_contract_id))
        .join(JournalEntry, (JournalEntry.company_id==PayrollSickReturn.company_id) &
            (JournalEntry.id==PayrollSickReturn.journal_entry_id))
        .where(PayrollSickReturn.company_id==company_id, PayrollSickReturn.kind=='employee',
            EmploymentContract.employee_id==employee_id, *effective_journal(as_of)))).all()
    for amount, currency in returned:
        target = totals(currency)
        target['returned_amount'] = target.get('returned_amount', Decimal(0))+amount
    from app.services.payroll_psp_recovery_guards import recovery_balance_adjustment
    recovery = await recovery_balance_adjustment(db, company_id=company_id,
        employee_id=employee_id, as_of=as_of)
    if recovery['case_ids']:
        target=totals('UAH')
        target['psp_principal_reclassified']=recovery['principal_reclassified']
        target['psp_actual_collection']=recovery['actual_collection']
        target['accrued_net']+=recovery['principal_reclassified']
        target['deducted_amount']=target.get('deducted_amount',Decimal(0))+recovery['actual_collection']
        issues.extend(recovery['issues'])
    for row in currencies.values():
        row.setdefault('returned_amount', Decimal(0))
        row.setdefault('advance_paid', Decimal(0))
        row.setdefault('deducted_amount', Decimal(0))
        row['balance']=None if issues else row['opening_amount']+row['accrued_net']-row['paid_net']-row['advance_paid']-row['deducted_amount']+row['returned_amount']
    return dict(company_id=company_id,employee_id=employee_id,as_of=as_of,complete=not issues,
        issues=sorted(set(issues)),balances=[currencies[key] for key in sorted(currencies)])

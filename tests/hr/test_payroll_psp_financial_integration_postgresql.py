"""Native PSP employee-month proof through actual paid attendance corrections.

Every identity, document and attendance source is SYNTHETIC. These tests use
real services and deployed SQL guards in the existing isolated PSP fixture.
They do not establish production-role ACL or independent normative approval.
"""
import os
from datetime import UTC, date, datetime, time
from decimal import Decimal as D
from uuid import uuid4

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from test_employee_foundation import employee_engine
import test_payroll_psp_monthly_postgresql as native
import test_payroll_tax_policy_corrections_postgresql as tax
from test_payroll_tax_policy_corrections_postgresql import tax_engine
from test_payroll_psp_claims_postgresql import psp_engine
from app.models.account import Account
from app.models.accounting_period import AccountingPeriod
from app.models.bank_account import BankAccount
from app.models.journal_entry import JournalEntry
from app.models.journal_entry_line import JournalEntryLine
from app.models.payroll import PayrollCalculation
from app.models.payroll_correction import PayrollCorrection
from app.models.payroll_psp import PayrollPSPMonthlyDecision as Decision, PayrollCalculationPSPBinding as Binding
from app.models.payroll_sick_correction_application import PayrollSickCorrectionApplication as Application, PayrollSickPayrollRevision as Revision
from app.models.payroll_statutory import PayrollStatutoryResult as Result, PayrollStatutoryResultLine as TaxLine
from app.models.time_attendance import AttendanceRecord, WorkSchedule, WorkScheduleDay, EmploymentScheduleAssignment
from app.schemas.payroll_attendance_correction import AttendanceCorrectionCreate
from app.services.accounting_posting import post_journal_entry
from app.services.payroll_accounting_service import generate_and_post_payroll_journal_entry
from app.services.payroll_attendance_correction_service import request_attendance_correction, apply_attendance_correction
from app.services.payroll_correction_source_evidence_service import capture_payroll_correction_source
from app.services.payroll_correction_recalculation_service import recalculate_minimum_wage_correction
from app.services.payroll_disbursement_service import create_payroll_disbursement, generate_and_post_payroll_disbursement_journal
from app.services.payroll_sick_return_service import register_sick_return
from app.services.payroll_sick_settlement_service import sick_settlement_summary
from app.services.payroll_statutory_service import PayrollStatutoryValidationError

pytestmark = [pytest.mark.asyncio, pytest.mark.skipif(
    os.getenv('RUN_POSTGRES_E2E') != '1', reason='Disposable PostgreSQL required')]
WORK_DAY, CORRECTED_ON = date(2026, 9, 10), date(2026, 10, 29)
HISTORY_MODELS = tax.HISTORY_MODELS + (Decision, Binding, AttendanceRecord, PayrollCorrection, Application, Revision)


async def _preserved(db, company_id, before):
    after = await tax._rows(db, company_id, HISTORY_MODELS)
    for table, rows in before.items():
        assert all(row in after[table] for row in rows), table


async def _prepare_finances(db, case):
    accounts = {}
    for code in ('92', '94', '378', '66', '64', '65', '311'):
        kind = 'expense' if code in ('92', '94') else 'asset' if code in ('378', '311') else 'liability'
        account = Account(company_id=case.company.id, code=code, name='SYNTHETIC PSP ' + code,
            account_type=kind, normal_balance='credit' if kind == 'liability' else 'debit',
            is_postable=True, is_system=True, is_active=True)
        db.add(account)
        await db.flush()
        accounts[code] = account.id
    for month in (9, 10):
        db.add(AccountingPeriod(company_id=case.company.id, year=2026, month=month,
            start_date=date(2026, month, 1), end_date=date(2026, month, 30 if month == 9 else 31),
            status='open', is_locked=False))
    case.bank = BankAccount(company_id=case.company.id, name='SYNTHETIC PSP payroll bank',
        account_number=uuid4().hex, currency_code='UAH', accounting_account_id=accounts['311'], is_active=True)
    db.add(case.bank)
    await db.flush()
    case.payable_account_id = accounts['66']
    case.taxes, case.payments, case.payment_journals = [], [], []
    for calculation in case.calculations:
        result = await native.assess(db, case, calculation)
        case.taxes.append(result)
        await generate_and_post_payroll_journal_entry(db, company_id=case.company.id,
            payroll_calculation_id=calculation.id, created_by=case.creator.id)
        payout = await create_payroll_disbursement(db, company_id=case.company.id,
            payroll_calculation_id=calculation.id, bank_account_id=case.bank.id,
            amount=result.net_amount, payment_date=native.END, created_by=case.creator.id,
            request_key='SYNTHETIC-PSP-PAID-' + str(calculation.id))
        case.payments.append(payout)
        case.payment_journals.append(await generate_and_post_payroll_disbursement_journal(
            db, company_id=case.company.id, payroll_disbursement_id=payout.id, created_by=case.creator.id))
    await db.commit()


async def _settlement(db, case, calculation_id):
    return await sick_settlement_summary(db, company_id=case.company.id,
        calculation_id=calculation_id, as_of=CORRECTED_ON)


async def test_paid_native_psp_attendance_rebuilds_every_peer_and_settles_only_real_deltas(psp_engine, monkeypatch):
    await tax._install_guard_migration(psp_engine, '13d4a7b8c066_attendance_financial_corrections.py')
    real_setup = native.setup_case

    async def setup_with_historical_attendance(db):
        case = await real_setup(db)
        case.employee.payment_iban = 'UA213223130000026007233566001'
        schedule = WorkSchedule(company_id=case.company.id, code='SYNTHETIC-PSP-5-DAY',
            name='Synthetic eight-hour weekdays', timezone='UTC', created_by=case.creator.id)
        db.add(schedule); await db.flush()
        for weekday in range(1,8):
            db.add(WorkScheduleDay(company_id=case.company.id, work_schedule_id=schedule.id,
                weekday=weekday, is_working_day=weekday<=5, start_time=time(9) if weekday<=5 else None,
                end_time=time(17) if weekday<=5 else None, break_minutes=0))
        db.add(EmploymentScheduleAssignment(company_id=case.company.id,
            employment_contract_id=case.contract.id, work_schedule_id=schedule.id,
            effective_from=date(2026,1,1), created_by=case.creator.id))
        await db.flush()
        # Seed the original time row before frozen inputs and calculations.
        db.add(AttendanceRecord(company_id=case.company.id, employment_contract_id=case.contract.id,
            work_date=WORK_DAY, status='present', worked_minutes=480, source='manual',
            actual_start_at=datetime(2026, 9, 10, 9, tzinfo=UTC),
            actual_end_at=datetime(2026, 9, 10, 17, tzinfo=UTC), created_by=case.creator.id))
        await db.flush()
        return case

    monkeypatch.setattr(native, 'setup_case', setup_with_historical_attendance)
    async with AsyncSession(psp_engine, expire_on_commit=False) as db:
        case = await native.seed_month(db, peers=True)
        await _prepare_finances(db, case)
        assert [row.gross_amount for row in case.calculations] == [D('2000'), D('2000')]
        assert [row.net_amount for row in case.taxes] == [D('1839.52'), D('1540')]
        before = await tax._rows(db, case.company.id, HISTORY_MODELS)
        original_decision = await db.scalar(select(Decision).where(Decision.company_id == case.company.id))
        old_decision_id = original_decision.id
        request = await request_attendance_correction(db, company_id=case.company.id,
            actor_id=case.creator.id, data=AttendanceCorrectionCreate(
                calculation_id=case.calculations[0].id, correction_date=CORRECTED_ON,
                request_key='SYNTHETIC-PSP-TIMESHEET', reason='SYNTHETIC documented absence correction',
                document_reference='SYNTHETIC independent approved timesheet reference',
                days=[dict(work_date=WORK_DAY, status='absent', worked_minutes=0)]))
        application = await apply_attendance_correction(db, company_id=case.company.id,
            request_id=request.id, actor_id=case.reviewer.id)
        await db.commit()  # Native complete-binding and financial completion guards.

        calculations, results, lines = await tax._new_rows(db, application)
        assert len(calculations) == len(results) == 2
        assert [row.revision for row in calculations] == [2, 2]
        assert [row.gross_amount for row in calculations] == [D('1000'), D('2000')]
        assert [row.net_amount for row in results] == [D('950'), D('1659.52')]
        assert sum(row.net_amount for row in results) - sum(row.net_amount for row in case.taxes) == D('-770')
        bindings = list((await db.scalars(select(Binding).where(Binding.company_id == case.company.id,
            Binding.calculation_id.in_(application.payroll_calculation_ids)))).all())
        assert {row.calculation_id for row in bindings} == set(application.payroll_calculation_ids)
        decision_ids = {row.decision_id for row in bindings}
        assert len(bindings) == 2 and len(decision_ids) == 1 and old_decision_id not in decision_ids
        new_decision = await db.get(Decision, next(iter(decision_ids)))
        assert D(new_decision.decision['entitlement']['applied']) == D('1664')
        assert D(new_decision.decision['entitlement']['eligible_wage']) == D('3000')
        pit = [row for row in lines if row.component == 'personal_income_tax']
        assert sum(row.benefit_amount_applied for row in pit) == D('1664')
        assert {row.source_psp_decision_id for row in pit} == decision_ids
        pit_by_result = {result.id: sum(row.amount for row in pit if row.payroll_statutory_result_id == result.id)
                         for result in results}
        assert [pit_by_result[row.id] for row in results] == [D('0'), D('240.48')]
        benefit_by_result = {result.id: sum(row.benefit_amount_applied for row in pit
                                          if row.payroll_statutory_result_id == result.id) for result in results}
        assert [benefit_by_result[row.id] for row in results] == [D('1000'), D('664')]
        # Unchanged secondary salary needs a new tax result because its share
        # of the one employee-month PSP changes when primary salary falls.
        revisions = list((await db.scalars(select(Revision).where(
            Revision.company_id == case.company.id, Revision.application_id == application.id)
            .order_by(Revision.original_calculation_id))).all())
        assert [row.net_delta for row in revisions] == [D('-889.52'), D('119.52')]
        assert all(row.journal_entry_id is not None for row in revisions)
        for revision in revisions:
            journal = await db.get(JournalEntry, revision.journal_entry_id)
            assert journal.status == 'posted' and journal.entry_date == CORRECTED_ON
            journal_lines = list((await db.scalars(select(JournalEntryLine).where(
                JournalEntryLine.journal_entry_id == journal.id))).all())
            assert sum(row.debit for row in journal_lines) == sum(row.credit for row in journal_lines)
        first, second = [await _settlement(db, case, row.id) for row in calculations]
        assert (first['employee_settled'], first['employee_due'], first['employee_overpayment']) == (D('1839.52'), 0, D('889.52'))
        assert (second['employee_settled'], second['employee_due'], second['employee_overpayment']) == (D('1540'), D('119.52'), 0)

        difference = await create_payroll_disbursement(db, company_id=case.company.id,
            payroll_calculation_id=calculations[1].id, bank_account_id=case.bank.id,
            amount=D('119.52'), payment_date=CORRECTED_ON, created_by=case.creator.id,
            request_key='SYNTHETIC-PSP-ONLY-DIFFERENCE')
        await generate_and_post_payroll_disbursement_journal(db, company_id=case.company.id,
            payroll_disbursement_id=difference.id, created_by=case.creator.id)
        returned = JournalEntry(company_id=case.company.id, entry_date=CORRECTED_ON,
            status='draft', created_by=case.creator.id, description='SYNTHETIC actual employee bank repayment')
        returned.lines = [
            JournalEntryLine(line_no=1, account_id=case.bank.accounting_account_id, debit=D('889.52'), credit=0),
            JournalEntryLine(line_no=2, account_id=case.payable_account_id, debit=0, credit=D('889.52'))]
        db.add(returned)
        await db.flush()
        await post_journal_entry(db, case.company.id, returned.id)
        await register_sick_return(db, company_id=case.company.id, calculation_id=calculations[0].id,
            journal_entry_id=returned.id, bank_account_id=case.bank.id, kind='employee',
            request_key='SYNTHETIC-PSP-ACTUAL-RETURN',
            document_reference='SYNTHETIC confirmed bank employee repayment', actor_id=case.creator.id)
        await db.commit()
        for calculation in calculations:
            state = await _settlement(db, case, calculation.id)
            assert state['employee_due'] == state['employee_overpayment'] == 0
        assert all(row.reversed_on is None and row.cancelled_at is None for row in case.payments)
        assert all(row.status == 'posted' for row in case.payment_journals)
        assert (await apply_attendance_correction(db, company_id=case.company.id,
            request_id=request.id, actor_id=case.reviewer.id)).id == application.id
        for calculation, result in zip(calculations, results):
            assert (await native.assess(db, case, calculation)).id == result.id
        await _preserved(db, case.company.id, before)
        assert len(list((await db.scalars(select(Decision).where(Decision.company_id == case.company.id))).all())) == 2
        assert len(list((await db.scalars(select(Binding).where(Binding.company_id == case.company.id))).all())) == 4


async def test_partial_generic_revision_cannot_reuse_peer_psp_and_outer_transaction_rolls_back(psp_engine):
    async with AsyncSession(psp_engine, expire_on_commit=False) as db:
        case = await native.seed_month(db, peers=True)
        for calculation in case.calculations:
            await native.assess(db, case, calculation)
        await db.commit()
        before = await tax._rows(db, case.company.id, HISTORY_MODELS)
        key, reason = 'SYNTHETIC-PSP-PARTIAL', 'SYNTHETIC revised full-time calendar reference'
        evidence = await capture_payroll_correction_source(db, company_id=case.company.id,
            original_payroll_calculation_id=case.calculations[0].id, request_key=key, reason=reason)
        assert evidence['source_evidence_complete'] is True
        # The public generic writer owns one calculation; its caller must not
        # commit it and then try to reuse another current peer's frozen PSP.
        with pytest.raises(PayrollStatutoryValidationError,
                           match='COORDINATED_EMPLOYEE_MONTH_REPLACEMENT_REQUIRED'):
            async with db.begin_nested():
                replacement, link = await recalculate_minimum_wage_correction(db,
                    company_id=case.company.id, original_payroll_calculation_id=case.calculations[0].id,
                    calculated_by=case.creator.id, request_key=key, reason=reason,
                    expected_source_fingerprint_sha256=evidence['source_fingerprint_sha256'],
                    corrected_minimum_wage_context={'full_time_norm_minutes': 11040,
                        'norm_reference': 'SYNTHETIC independently confirmed revised calendar'})
                assert replacement.revision == 2 and link.replacement_payroll_calculation_id == replacement.id
                await native.assess(db, case, replacement)
        await db.commit()
        assert await tax._rows(db, case.company.id, HISTORY_MODELS) == before

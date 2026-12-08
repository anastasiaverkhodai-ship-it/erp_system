"""Actual all-peer payroll/PSP/accounting corrections, with SYNTHETIC evidence."""
import os
from datetime import date
from decimal import Decimal as D
from uuid import uuid4
import pytest
import pytest_asyncio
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
from app.models.payroll import PayrollCalculationLine
from app.models.payroll_correction import PayrollCorrection
from app.models.payroll_minimum_wage_correction import PayrollMinimumWageCorrectionRequest as Request, PayrollMinimumWageCorrectionReview as Review
from app.models.payroll_psp import PayrollPSPMonthlyDecision as Decision, PayrollCalculationPSPBinding as Binding
from app.models.payroll_sick_correction_application import PayrollSickCorrectionApplication as Application, PayrollSickPayrollRevision as Revision
from app.schemas.payroll_minimum_wage_correction import MinimumWageMonthCorrectionCreate
from app.services.payroll_minimum_wage_correction_service import request_minimum_wage_month_correction, apply_minimum_wage_month_correction, MinimumWageMonthCorrectionError
from app.services.payroll_accounting_service import generate_and_post_payroll_journal_entry
from app.services.payroll_disbursement_service import create_payroll_disbursement, generate_and_post_payroll_disbursement_journal
from app.services.payroll_sick_settlement_service import sick_settlement_summary

pytestmark = [pytest.mark.asyncio, pytest.mark.skipif(
    os.getenv('RUN_POSTGRES_E2E') != '1', reason='Disposable PostgreSQL required')]
CORRECTED_ON = date(2026, 10, 29)
HISTORY_MODELS = tax.HISTORY_MODELS + (Decision, Binding, PayrollCorrection, Application, Revision, Request, Review)


@pytest_asyncio.fixture
async def minimum_month_engine(psp_engine):
    await tax._install_guard_migration(psp_engine, 'p13psprecalc261208_psp_recalculation.py')
    await tax._install_guard_migration(psp_engine, 'p13minmonth261208_minimum_wage_month_corrections.py')
    yield psp_engine


async def _seed(db, *, posted):
    case = await native.seed_month(db, peers=True)
    case.employee.payment_iban = 'UA213223130000026007233566001'
    accounts = {}
    for code in ('92', '94', '378', '66', '64', '65', '311'):
        kind = 'expense' if code in ('92', '94') else 'asset' if code in ('378', '311') else 'liability'
        account = Account(company_id=case.company.id, code=code, name='SYNTHETIC guarantee ' + code,
            account_type=kind, normal_balance='credit' if kind == 'liability' else 'debit',
            is_postable=True, is_system=True, is_active=True)
        db.add(account)
        await db.flush()
        accounts[code] = account.id
    for month in (9, 10):
        db.add(AccountingPeriod(company_id=case.company.id, year=2026, month=month,
            start_date=date(2026, month, 1), end_date=date(2026, month, 30 if month == 9 else 31),
            status='open', is_locked=False))
    case.bank = BankAccount(company_id=case.company.id, name='SYNTHETIC guarantee bank',
        account_number=uuid4().hex, currency_code='UAH', accounting_account_id=accounts['311'], is_active=True)
    db.add(case.bank)
    await db.flush()
    case.taxes, case.payments, case.payment_journals = [], [], []
    for calculation in case.calculations:
        result = await native.assess(db, case, calculation)
        case.taxes.append(result)
        if posted:
            await generate_and_post_payroll_journal_entry(db, company_id=case.company.id,
                payroll_calculation_id=calculation.id, created_by=case.creator.id)
            payment = await create_payroll_disbursement(db, company_id=case.company.id,
                payroll_calculation_id=calculation.id, bank_account_id=case.bank.id,
                amount=result.net_amount, payment_date=native.END, created_by=case.creator.id,
                request_key='SYNTHETIC-PAID-' + str(calculation.id))
            case.payments.append(payment)
            case.payment_journals.append(await generate_and_post_payroll_disbursement_journal(
                db, company_id=case.company.id, payroll_disbursement_id=payment.id, created_by=case.creator.id))
    await db.commit()
    return case


def _data(case, norm, *, anchor=None, key='SYNTHETIC-MONTH-GUARANTEE', correction_date=CORRECTED_ON):
    return MinimumWageMonthCorrectionCreate(calculation_id=anchor or case.calculations[0].id,
        request_key=key, reason='SYNTHETIC independently documented full-time norm correction',
        correction_date=correction_date, evidence_date=date(2026, 10, 27),
        evidence_reference='SYNTHETIC corrected full-time calendar signed evidence',
        corrected_minimum_wage_context={'full_time_norm_minutes': norm,
            'norm_reference': 'SYNTHETIC verified revised full-time norm'})


async def _apply(db, case, request):
    return await apply_minimum_wage_month_correction(db, company_id=case.company.id,
        request_id=request.id, actor_id=case.reviewer.id)


async def _retained(db, company_id, before):
    after = await tax._rows(db, company_id, HISTORY_MODELS)
    for table, rows in before.items():
        assert all(row in after[table] for row in rows), table


@pytest.mark.parametrize('posted,norm,gross,net,benefit', [
    (False, 3840, D('2161.75'), D('1964.06'), D('1664')),
    (True, 3840, D('2161.75'), D('1964.06'), D('1664')),
    (True, 2880, D('2882.33'), D('2219.39'), D(0)),
    (True, 11040, D('2000'), D('1839.52'), D('1664')),
], ids=['unposted-full-accrual', 'paid-positive-delta', 'paid-income-threshold-loss', 'paid-zero-delta'])
async def test_reviewed_minimum_context_rebuilds_complete_native_psp_month(
        minimum_month_engine, posted, norm, gross, net, benefit):
    async with AsyncSession(minimum_month_engine, expire_on_commit=False) as db:
        case = await _seed(db, posted=posted)
        before = await tax._rows(db, case.company.id, HISTORY_MODELS)
        data = _data(case, norm)
        request = await request_minimum_wage_month_correction(db, company_id=case.company.id,
            data=data, actor_id=case.creator.id)
        assert request.source_snapshot['schema'] == 'payroll-minimum-wage-month-source-v1'
        assert request.source_snapshot['calculation_ids'] == [calc.id for calc in case.calculations]
        assert len(request.source_snapshot['replacement_plan']) == 2
        assert (await request_minimum_wage_month_correction(db, company_id=case.company.id,
            data=data, actor_id=case.creator.id)).id == request.id
        await db.commit()
        with pytest.raises(MinimumWageMonthCorrectionError, match='Independent reviewer'):
            await apply_minimum_wage_month_correction(db, company_id=case.company.id,
                request_id=request.id, actor_id=case.creator.id)
        application = await _apply(db, case, request)
        await db.commit()  # Includes actual source/independent-review/completion guards.
        calculations, results, lines = await tax._new_rows(db, application)
        assert application.source_kind == 'min_wage' and len(calculations) == 2
        assert [row.revision for row in calculations] == [2, 2]
        assert [row.gross_amount for row in calculations] == [gross, D('2000')]
        assert [row.net_amount for row in results] == [net, D('1540')]
        assert calculations[0].minimum_wage_assessment['request']['full_time_norm_minutes'] == norm
        assert calculations[1].minimum_wage_assessment['request'] == case.calculations[1].minimum_wage_assessment['request']
        bindings = list((await db.scalars(select(Binding).where(Binding.company_id == case.company.id,
            Binding.calculation_id.in_(application.payroll_calculation_ids)))).all())
        assert len(bindings) == 2 and len({row.decision_id for row in bindings}) == 1
        decision = await db.get(Decision, bindings[0].decision_id)
        assert set(decision.source_snapshot['calculation_ids']) == set(application.payroll_calculation_ids)
        assert decision.source_snapshot['claim_selection']['mode'] == 'reviewed_min_wage'
        assert decision.source_snapshot['claim_selection']['minimum_wage_request_id'] == request.id
        assert D(decision.decision['entitlement']['applied']) == benefit
        assert sum(row.benefit_amount_applied for row in lines if row.component == 'personal_income_tax') == benefit
        review = await db.scalar(select(Review).where(Review.company_id == case.company.id, Review.request_id == request.id))
        assert review.reviewed_by == case.reviewer.id and review.reviewed_by != request.created_by
        assert review.reviewed_fingerprint == request.fingerprint and review.reviewed_source_sha256 == request.source_sha256
        revisions = list((await db.scalars(select(Revision).where(Revision.company_id == case.company.id,
            Revision.application_id == application.id).order_by(Revision.original_calculation_id))).all())
        if posted:
            assert len(revisions) == 2
            assert [row.net_delta for row in revisions] == [net - D('1839.52'), D(0)]
            assert revisions[1].journal_entry_id is None
            assert (revisions[0].journal_entry_id is None) == (net == D('1839.52'))
        else:
            assert revisions == []
            for calc in calculations:
                journal = await db.scalar(select(JournalEntry).where(JournalEntry.company_id == case.company.id,
                    JournalEntry.payroll_calculation_id == calc.id, JournalEntry.reversal_of_id.is_(None)))
                assert journal.status == 'posted' and journal.entry_date == CORRECTED_ON
        for calc, result, old in zip(calculations, results, case.taxes):
            state = await sick_settlement_summary(db, company_id=case.company.id,
                calculation_id=calc.id, as_of=CORRECTED_ON)
            paid = old.net_amount if posted else D(0)
            assert state['employee_settled'] == paid
            assert state['employee_due'] == result.net_amount - paid
            assert state['employee_overpayment'] == 0
            if state['employee_due']:
                payment = await create_payroll_disbursement(db, company_id=case.company.id,
                    payroll_calculation_id=calc.id, bank_account_id=case.bank.id,
                    amount=state['employee_due'], payment_date=CORRECTED_ON, created_by=case.creator.id,
                    request_key='SYNTHETIC-REVIEWED-DIFFERENCE-' + str(calc.id))
                await generate_and_post_payroll_disbursement_journal(db, company_id=case.company.id,
                    payroll_disbursement_id=payment.id, created_by=case.creator.id)
        await db.commit()
        for calc in calculations:
            state = await sick_settlement_summary(db, company_id=case.company.id, calculation_id=calc.id, as_of=CORRECTED_ON)
            assert state['employee_due'] == state['employee_overpayment'] == 0
        assert all(row.cancelled_at is None and row.reversed_on is None for row in case.payments)
        assert all(row.status == 'posted' for row in case.payment_journals)
        assert (await _apply(db, case, request)).id == application.id
        for calc, result in zip(calculations, results):
            assert (await native.assess(db, case, calc)).id == result.id
        await _retained(db, case.company.id, before)
        assert len(list((await db.scalars(select(Decision).where(Decision.company_id == case.company.id))).all())) == 2
        assert len(list((await db.scalars(select(Binding).where(Binding.company_id == case.company.id))).all())) == 4
        # All original non-guarantee earning lines are preserved in successors.
        for old, new in zip(case.calculations, calculations):
            def values(rows):
                excluded = {'id', 'payroll_calculation_id', 'created_at'}
                return [{column.name: getattr(row, column.name) for column in row.__table__.columns
                    if column.name not in excluded} for row in rows if row.line_type != 'minimum_wage']
            old_lines = list((await db.scalars(select(PayrollCalculationLine).where(
                PayrollCalculationLine.payroll_calculation_id == old.id).order_by(PayrollCalculationLine.line_no))).all())
            new_lines = list((await db.scalars(select(PayrollCalculationLine).where(
                PayrollCalculationLine.payroll_calculation_id == new.id).order_by(PayrollCalculationLine.line_no))).all())
            assert values(old_lines) == values(new_lines)
        if norm == 11040:
            # Zero-delta application is still an immutable chronology boundary.
            with pytest.raises(ValueError, match='precede|before|prior'):
                await request_minimum_wage_month_correction(db, company_id=case.company.id,
                    actor_id=case.creator.id, data=_data(case, 11520, anchor=calculations[0].id,
                        key='SYNTHETIC-BACKDATED', correction_date=date(2026, 10, 28)))
            next_request = await request_minimum_wage_month_correction(db, company_id=case.company.id,
                actor_id=case.creator.id, data=_data(case, 11520, anchor=calculations[0].id,
                    key='SYNTHETIC-NEXT-ZERO', correction_date=date(2026, 10, 30)))
            successor = await _apply(db, case, next_request)
            await db.commit()
            next_revisions = list((await db.scalars(select(Revision).where(Revision.application_id == successor.id))).all())
            assert len(next_revisions) == 2 and all(row.net_delta == 0 and row.journal_entry_id is None for row in next_revisions)
            for identifier in successor.payroll_calculation_ids:
                state = await sick_settlement_summary(db, company_id=case.company.id, calculation_id=identifier,
                    as_of=date(2026, 10, 30))
                assert state['employee_due'] == state['employee_overpayment'] == 0


async def test_failed_real_financial_post_rolls_back_whole_minimum_month_application(minimum_month_engine, monkeypatch):
    import app.services.accounting_posting as posting
    async with AsyncSession(minimum_month_engine, expire_on_commit=False) as db:
        case = await _seed(db, posted=True)
        request = await request_minimum_wage_month_correction(db, company_id=case.company.id,
            data=_data(case, 3840), actor_id=case.creator.id)
        await db.commit()
        before = await tax._rows(db, case.company.id, HISTORY_MODELS)
        real_post = posting.post_journal_entry
        async def fail_after_actual_post(*args, **kwargs):
            await real_post(*args, **kwargs)
            raise RuntimeError('SYNTHETIC failure after actual correction journal posting')
        with monkeypatch.context() as context:
            context.setattr(posting, 'post_journal_entry', fail_after_actual_post)
            with pytest.raises(RuntimeError, match='after actual correction'):
                await _apply(db, case, request)
        await db.commit()
        assert await tax._rows(db, case.company.id, HISTORY_MODELS) == before
        application = await _apply(db, case, request)
        await db.commit()
        assert len(application.payroll_calculation_ids) == 2

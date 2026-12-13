"""Synthetic employers, native payroll, tax and journal rows on a disposable database."""
from copy import deepcopy
from datetime import date
from decimal import Decimal as D
import os
from types import SimpleNamespace

import pytest
from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.journal_entry import JournalEntry
from app.models.leave_request import LeaveRequest
from app.models.payroll_opening import PayrollEarningsHistory
from app.models.payroll_sick_leave import PayrollSickLeaveCalculation as Sick
from app.services.payroll_accounting_service import (
    generate_and_post_payroll_journal_entry, PayrollAccountingReconciliationError,
)
from app.services.payroll_sick_history_service import calculate_sick_from_history
from app.services.payroll_sick_leave_service import derive_sick_pay_lines, PayrollSickLeaveDerivationError
from app.services.payroll_sick_mixed_release import require_releasable_sick_source, require_releasable_sick_payment
from app.services.payroll_disbursement_service import PayrollDisbursementSourceStateError
from test_employee_foundation import employee_engine
from test_payroll_internal_sick_salary_postgresql import internal_setup, additional_first_day_job
from test_payroll_sick_accounting import sick_accounting_setup

pytestmark = [pytest.mark.asyncio, pytest.mark.skipif(
    os.getenv('RUN_POSTGRES_E2E') != '1', reason='Disposable PostgreSQL required')]


@pytest.mark.parametrize('child', [False, True])
@pytest.mark.parametrize('excess', [D(0), D('0.01')])
async def test_mixed_external_peak_uses_its_own_month_before_journal(employee_engine, child, excess):
    async with AsyncSession(employee_engine, expire_on_commit=False) as db:
        company, actor, contract, calc, line, tax, accounts = await sick_accounting_setup(
            db, child_care=child, external=True, minimum_salary=True, external_peak=D('151353') + excess)
        source = await db.get(Sick, line.source_sick_leave_calculation_id)
        co, src_id = company.id, source.id
        assert source.eligible_earnings == 8647 and source.sick_pay_amount == D('2840.70')
        assert (tax.gross_amount, tax.net_amount, tax.employer_contribution_amount) == (
            D('12840.70'), D('9887.33'), D('2824.95'))
        history = deepcopy(source.insurance_assessment)
        assert history['external_employment']['monthly_basis'][0]['monthly_source_proof']['actual_months'][0]['month'] == '2025-09-01'
        await db.commit()
        kwargs = dict(company_id=co, payroll_calculation_id=calc.id, created_by=actor.id)
        if excess:
            with pytest.raises(PayrollAccountingReconciliationError, match='2025-09'):
                await generate_and_post_payroll_journal_entry(db, **kwargs)
            with pytest.raises(PayrollDisbursementSourceStateError, match='2025-09'):
                await require_releasable_sick_payment(db, co, calc.id, PayrollDisbursementSourceStateError)
            assert not await db.scalar(select(func.count(JournalEntry.id)).where(JournalEntry.company_id == co))
        else:
            journal = await generate_and_post_payroll_journal_entry(db, **kwargs)
            assert (await generate_and_post_payroll_journal_entry(db, **kwargs)).id == journal.id
            assert sum(x.debit for x in journal.lines if x.account_id == accounts['378']) == (
                D('2840.70') if child else D('1420.35'))
            assert sum(x.debit for x in journal.lines) == sum(x.credit for x in journal.lines) == D('15665.65')
            await require_releasable_sick_payment(db, co, calc.id, PayrollDisbursementSourceStateError)
        await db.execute(text('SET CONSTRAINTS ALL IMMEDIATE'))
        await db.commit()
    async with AsyncSession(employee_engine) as db:
        assert (await db.get(Sick, src_id)).insurance_assessment == history
        assert await db.scalar(select(func.count(JournalEntry.id)).where(JournalEntry.company_id == co)) == (0 if excess else 1)


@pytest.mark.parametrize('extra,excess', [(False, False), (False, True), (True, False), (True, True)])
async def test_internal_peak_preserves_primary_and_checks_every_salary(employee_engine, extra, excess):
    async with AsyncSession(employee_engine, expire_on_commit=False) as db:
        co, user, primary, own, _, leave, _, args = await internal_setup(db, primary_calculated=False)
        history = await db.scalar(select(PayrollEarningsHistory).where(
            PayrollEarningsHistory.employment_contract_id == primary.id,
            PayrollEarningsHistory.month == date(2025, 9, 1)))
        history.sick_earnings = history.gross_amount = D(160000) - D(24352 if extra else 15220) + (D('.01') if excess else 0)
        await db.flush()
        peer_leave = await db.scalar(select(LeaveRequest).where(
            LeaveRequest.employment_contract_id == primary.id, LeaveRequest.start_date == leave.start_date))
        peer = await calculate_sick_from_history(db, **dict(args, leave_request_id=peer_leave.id))
        frozen = deepcopy(peer.insurance_assessment)
        if extra:
            await additional_first_day_job(db, co, user, primary, leave)
        source = await calculate_sick_from_history(db, **args)
        assert source.sick_pay_amount == D(3500)
        assert D(source.insurance_assessment['internal_salary_basis']['combined_average']) * 31 < D(172940)
        await db.commit()
        action = dict(company_id=co.id, payroll_input=SimpleNamespace(employment_contract_id=own.id),
                      period=SimpleNamespace(start_date=date(2026, 9, 1), end_date=date(2026, 9, 30)))
        if excess:
            with pytest.raises(PayrollSickLeaveDerivationError, match='2025-09'):
                await derive_sick_pay_lines(db, **action)
        else:
            line, = await derive_sick_pay_lines(db, **action)
            assert line['source_sick_leave_calculation_id'] == source.id and line['amount'] == 1500
        await db.refresh(peer)
        assert peer.insurance_assessment == frozen
        assert (await calculate_sick_from_history(db, **args)).id == source.id
        await require_releasable_sick_source(db, peer)

@pytest.mark.parametrize('child', [False, True])
async def test_paid_external_case_stops_ambiguous_revision_and_retains_actual_cash(employee_engine, child):
    from app.models.payroll import PayrollCalculationLine
    from app.models.payroll_disbursement import PayrollDisbursement
    from app.models.payroll_insurance_evidence import PayrollInsuranceEvidence
    from app.schemas.payroll_insurance_evidence import InsuranceEvidenceCreate
    from app.services.payroll_disbursement_service import (
        create_payroll_disbursement, generate_and_post_payroll_disbursement_journal,
    )
    from app.services.payroll_insurance_evidence_service import create_insurance_evidence, review_insurance_evidence
    from app.services.payroll_insurance_funding_service import register_insurance_funding
    from app.services.payroll_sick_leave_service import PayrollSickLeaveConflictError
    from app.services.payroll_sick_replacement_source_service import materialize_sick_replacement
    from test_payroll_insurance_funding import setup, receipt, request

    async with AsyncSession(employee_engine, expire_on_commit=False) as db:
        co, user, contract, calc, accrual, accounts, bank = await setup(
            db, external=True, minimum_salary=True, child_care=child)
        sick = await db.scalar(select(Sick).join(PayrollCalculationLine,
            PayrollCalculationLine.source_sick_leave_calculation_id == Sick.id)
            .where(PayrollCalculationLine.payroll_calculation_id == calc.id))
        from app.models.employee import Employee
        employee = await db.get(Employee, contract.employee_id)
        employee.payment_iban = 'UA213223130000026007233566001'
        await db.flush()
        before = deepcopy(sick.insurance_assessment)
        funding = D('2840.70') if child else D('1420.35')
        income = await receipt(db, co, user, accounts, bank, funding)
        await register_insurance_funding(db, company_id=co.id,
            data=request(income, bank, calc, funding, 'mixed-receipt'), created_by=user.id)
        payment = await create_payroll_disbursement(db, company_id=co.id, payroll_calculation_id=calc.id,
            bank_account_id=bank.id, payment_date=date(2026, 9, 30), created_by=user.id,
            amount=D(100), request_key='mixed-sick-partial')
        posted = await generate_and_post_payroll_disbursement_journal(db,
            company_id=co.id, payroll_disbursement_id=payment.id, created_by=user.id)
        old = await db.get(PayrollInsuranceEvidence, sick.insurance_evidence_id)
        values = {k: deepcopy(getattr(old, k)) for k in InsuranceEvidenceCreate.model_fields}
        cert = values['external_employment']['certificates'][0]
        cert['months'][0]['contribution_bearing_earnings'] = '151353.01'
        cert['case_average_daily'] = str((D('481353.01') / 365).quantize(D('.0001')))
        cert['document'].update(sha256='c' * 64, reference='SYNTHETIC replacement certificate')
        cert['case_average_document'].update(sha256='e' * 64, reference='SYNTHETIC corrected average')
        values['request_key'] = 'SYNTHETIC correction after payment'
        corrected = await create_insurance_evidence(db, company_id=co.id,
            data=InsuranceEvidenceCreate(**values), created_by=user.id)
        await review_insurance_evidence(db, company_id=co.id, evidence_id=corrected.id,
            reviewed_by=old.reviewed_by, approved=True)
        await db.commit()
        co_id, source_id, pay_id = co.id, sick.id, payment.id
        journals = {accrual.id, income.id, posted.id}
        with pytest.raises(PayrollSickLeaveConflictError, match='2025-09'):
            await materialize_sick_replacement(db, company_id=co_id, original_calculation_id=source_id,
                insurance_evidence_id=corrected.id, calculated_by=old.reviewed_by)
        await db.commit()
    async with AsyncSession(employee_engine) as db:
        assert (await db.get(Sick, source_id)).insurance_assessment == before
        assert (await db.get(PayrollDisbursement, pay_id)).amount == D(100)
        assert not await db.scalar(select(func.count(Sick.id)).where(Sick.supersedes_id == source_id))
        assert set((await db.scalars(select(JournalEntry.id).where(
            JournalEntry.company_id == co_id, JournalEntry.status == 'posted'))).all()) == journals

@pytest.mark.parametrize('kind,amount,zero,allowed', [
    ('unclassified', '999999', False, False),
    ('contractual_salary', '129560.00', False, True),
    ('contractual_salary', '129560.01', False, False),
    ('contractual_salary', '15220', True, True),
    ('contractual_salary', '15219', True, False),
    ('accrued_salary', '15220', True, False),
])
async def test_external_case_statement_is_not_ignored_or_counted_twice(employee_engine, kind, amount, zero, allowed):
    from app.models.employee import Employee
    from app.schemas.payroll_insurance_evidence import InsuranceEvidenceCreate
    from app.services.payroll_insurance_evidence_service import create_insurance_evidence, review_insurance_evidence
    from test_payroll_external_replacement_proof import other_job
    from test_payroll_sick_first_day import setup_first_day
    async with AsyncSession(employee_engine, expire_on_commit=False) as db:
        company, actor, contract, _, leave, base = await setup_first_day(db)
        contract.employment_kind = 'external_secondary'
        employee = await db.get(Employee, contract.employee_id)
        employee.tax_number = '1234567890'
        await db.flush()
        packet = other_job(contract.id)
        cert = packet['certificates'][0]
        if zero:
            for wage in cert['months']:
                wage['contribution_bearing_earnings'] = '0.00'
        else:
            cert['case_average_daily'] = '986.3014'
        cert['case_month'].update(amount_kind=kind, amount=amount)
        values = {k: getattr(base, k) for k in InsuranceEvidenceCreate.model_fields}
        values.update(request_key='SYNTHETIC-reviewed-external-month', external_employment=packet)
        evidence = await create_insurance_evidence(db, company_id=company.id,
            data=InsuranceEvidenceCreate(**values), created_by=actor.id)
        await review_insurance_evidence(db, company_id=company.id, evidence_id=evidence.id,
            reviewed_by=base.reviewed_by, approved=True)
        sick = await calculate_sick_from_history(db, company_id=company.id, leave_request_id=leave.id,
            insurance_evidence_id=evidence.id, calculated_by=actor.id)
        await db.commit()
        await db.refresh(sick)
        if allowed:
            await require_releasable_sick_source(db, sick)
        else:
            with pytest.raises(ValueError, match='Unclassified|ceiling|dated replacement|does not reconcile'):
                await require_releasable_sick_source(db, sick)
        assert sick.sick_pay_amount == 7000
        assert not await db.scalar(select(func.count(JournalEntry.id)).where(JournalEntry.company_id == company.id))

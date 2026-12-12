"""Synthetic monthly source reconciliation; no claim of normative approval."""
import os
from copy import deepcopy
from datetime import date
from decimal import Decimal as D

import pytest
from sqlalchemy import select, func, text
from sqlalchemy.ext.asyncio import AsyncSession

from test_employee_foundation import employee_engine
from test_payroll_internal_sick_salary_postgresql import internal_setup, additional_first_day_job
from test_payroll_sick_first_day import setup_first_day
from app.models.leave_request import LeaveRequest
from app.models.payroll_opening import PayrollEarningsHistory
from app.models.payroll_sick_leave import PayrollSickLeaveCalculation as Sick
from app.services.payroll_sick_history_service import calculate_sick_from_history
from app.services.payroll_sick_leave_service import PayrollSickLeaveDerivationError
from app.services.payroll_internal_sick_salary_service import validate_internal_salary_snapshot
from app.services.payroll_sick_first_day_service import first_day_salary_basis

pytestmark = [pytest.mark.asyncio, pytest.mark.skipif(
    os.getenv('RUN_POSTGRES_E2E') != '1', reason='Isolated PostgreSQL required')]


def _proof(result):
    proof = result.insurance_assessment['internal_salary_basis']['monthly_source_proof']
    assert proof['scope'] == 'SOURCE_RECONCILIATION_ONLY'
    assert proof['approval'] == 'PENDING_INDEPENDENT_REVIEW'
    assert proof['normative_allocation'] == 'PENDING_NORMATIVE_DECISION'
    return proof


@pytest.mark.parametrize('excluded', [False, True])
async def test_mixed_basis_retains_actual_months_separately_from_nominal_salary(employee_engine, excluded):
    async with AsyncSession(employee_engine, expire_on_commit=False) as db:
        company, user, primary, secondary, rate, leave, peer, args = await internal_setup(db, excluded=excluded)
        peer_before = deepcopy(peer.insurance_assessment)
        row = await calculate_sick_from_history(db, **args)
        proof = _proof(row)
        assert row.daily_benefit_amount == D(500) and row.sick_pay_amount == D(3500)
        assert len(proof['actual_months']) == 12
        assert sum(D(month['observed_actual_earnings']) for month in proof['actual_months']) == peer.eligible_earnings
        assert proof['nominal_monthly_total'] == '15220'
        assert {source['contract_id'] for source in proof['replacement_sources']} == {secondary.id}
        excluded_sources = proof['replacement_sources'][0].get('excluded_reference_sources', [])
        assert len(excluded_sources) == (12 if excluded else 0)
        if excluded:
            assert {source['source_type'] for source in excluded_sources} == {'earnings_history'}
            assert all(D(source['earnings_amount']) == D(source['eligible_days']) == 0
                       for source in excluded_sources)
            assert excluded_sources[0]['source_period_start'] == '2025-09-01'
            assert excluded_sources[-1]['source_period_end'] == '2026-08-31'
        assert all({job['contract_id'] for job in month['actual_jobs']} == {primary.id}
                   for month in proof['actual_months'])
        assert all(not month['actual_jobs_without_month_source'] for month in proof['actual_months'])
        assert peer.insurance_assessment == peer_before
        await db.commit()
        assert (await calculate_sick_from_history(db, **args)).id == row.id
        assert _proof(row) == proof


@pytest.mark.parametrize('reverse', [False, True])
async def test_multiple_nominal_salaries_have_same_source_proof_in_either_order(employee_engine, reverse):
    async with AsyncSession(employee_engine, expire_on_commit=False) as db:
        company, user, primary, a, rate, leave, peer, args = await internal_setup(db)
        b, _, b_leave = await additional_first_day_job(db, company, user, primary, leave)
        requests = [args, dict(args, leave_request_id=b_leave.id)]
        if reverse:
            requests.reverse()
        first = await calculate_sick_from_history(db, **requests[0])
        second = await calculate_sick_from_history(db, **requests[1])
        assert _proof(first) == _proof(second)
        assert _proof(first)['nominal_monthly_total'] == '24352'
        assert {item['contract_id'] for item in _proof(first)['replacement_sources']} == {a.id, b.id}
        assert len(_proof(first)['actual_months']) == 12
        await db.execute(text('SET CONSTRAINTS ALL IMMEDIATE'))
        company_id = company.id
        await db.rollback()
        assert await db.scalar(text('SELECT count(*) FROM companies WHERE id=:id'), {'id': company_id}) == 0


async def test_all_replacement_jobs_do_not_invent_historical_months(employee_engine):
    async with AsyncSession(employee_engine, expire_on_commit=False) as db:
        company, user, primary, _, leave, evidence = await setup_first_day(db)
        args = dict(company_id=company.id, leave_request_id=leave.id,
                    insurance_evidence_id=evidence.id, calculated_by=user.id)
        first = await calculate_sick_from_history(db, **args)
        secondary, _, other_leave = await additional_first_day_job(db, company, user, primary, leave)
        second = await calculate_sick_from_history(db, **dict(args, leave_request_id=other_leave.id))
        proof = _proof(second)
        assert proof['actual_months'] == []
        assert proof['nominal_monthly_total'] == '39572'
        assert {item['contract_id'] for item in proof['replacement_sources']} == {primary.id, secondary.id}
        assert first.sick_pay_amount == D(7000) and second.sick_pay_amount == D(2100)
        await db.commit()


async def test_monthly_peak_is_visible_without_assigning_replacement_to_that_month(employee_engine):
    async with AsyncSession(employee_engine, expire_on_commit=False) as db:
        company, user, primary, secondary, _, leave, _, args = await internal_setup(db, primary_calculated=False)
        history = await db.scalar(select(PayrollEarningsHistory).where(
            PayrollEarningsHistory.company_id == company.id,
            PayrollEarningsHistory.employment_contract_id == primary.id,
            PayrollEarningsHistory.month == date(2025, 9, 1)))
        # Original import is prepared before any calculation consumes it.
        history.gross_amount = history.sick_earnings = D(200000)
        await db.flush()
        primary_leave = await db.scalar(select(LeaveRequest).where(
            LeaveRequest.company_id == company.id, LeaveRequest.employment_contract_id == primary.id,
            LeaveRequest.start_date == leave.start_date))
        peer = await calculate_sick_from_history(db, **dict(args, leave_request_id=primary_leave.id))
        row = await calculate_sick_from_history(db, **args)
        assert D(row.insurance_assessment['internal_salary_basis']['combined_average']) * 31 < D(172940)
        peak = next(item for item in _proof(row)['actual_months'] if item['month'] == '2025-09-01')
        assert peak['observed_actual_earnings'] == peak['maximum'] == '160000'
        assert _proof(row)['nominal_monthly_total'] == '15220'
        assert history.sick_earnings == 200000  # The ordinary p3/p4 cap never rewrites the import.
        assert peer.eligible_earnings < sum((D(x.sick_earnings) for x in (await db.scalars(
            select(PayrollEarningsHistory).where(PayrollEarningsHistory.employment_contract_id == primary.id))).all()), D(0))
        # A low average is expressly not marked compliant with mixed p28/p30.
        assert _proof(row)['normative_allocation'] == 'PENDING_NORMATIVE_DECISION'
        await db.commit()


@pytest.mark.parametrize('defect', ['missing_source', 'changed_actual_amount', 'dated_nominal_salary'])
async def test_frozen_monthly_source_proof_rejects_missing_or_changed_attribution(employee_engine, defect):
    async with AsyncSession(employee_engine, expire_on_commit=False) as db:
        company, user, primary, secondary, _, leave, _, args = await internal_setup(db)
        other, _, _ = await additional_first_day_job(db, company, user, primary, leave)
        row = await calculate_sick_from_history(db, **args)
        snapshot = deepcopy(row.insurance_assessment['internal_salary_basis'])
        if defect == 'dated_nominal_salary':
            target = next(item for item in snapshot['other_jobs'] if item['contract_id'] == other.id)
            target['monthly_source_basis']['sources'][0].update(
                source_period_start='2026-08-01', source_period_end='2026-08-31')
        else:
            target = next(item for item in snapshot['other_jobs'] if item['contract_id'] == primary.id)
            if defect == 'missing_source':
                target['monthly_source_basis']['sources'].pop()
            else:
                target['monthly_source_basis']['sources'][0]['earnings_amount'] = '1'
        basis = await first_day_salary_basis(db, company_id=company.id, contract=secondary,
                                            case_start=leave.start_date, limited=False)
        with pytest.raises(PayrollSickLeaveDerivationError):
            validate_internal_salary_snapshot(snapshot, basis=basis, contract_id=secondary.id,
                                              case_start=leave.start_date)
        assert (await calculate_sick_from_history(db, **args)).id == row.id
        assert row.insurance_assessment['internal_salary_basis'] != snapshot


@pytest.mark.parametrize('salary,recent,daily', [
    (D(152200), D(12), D(5000)), (D(200000), D(5), D('284.07')),
])
async def test_january_absent_reference_accepts_only_ceiling_independent_results(employee_engine, salary, recent, daily):
    async with AsyncSession(employee_engine, expire_on_commit=False) as db:
        company, user, _, _, leave, evidence = await setup_first_day(
            db, salary=salary, recent=recent, hire=date(2026, 1, 1))
        leave.end_date = date(2026, 1, 31)
        await db.flush()
        args = dict(company_id=company.id, leave_request_id=leave.id,
                    insurance_evidence_id=evidence.id, calculated_by=user.id)
        row = await calculate_sick_from_history(db, **args)
        assert row.reference_period_start is None and row.reference_period_end is None
        assert row.daily_benefit_amount == daily and row.sick_pay_amount == daily * 31
        assert row.insurance_assessment['limit_reference_end'] == '2025-12-31'
        assert D(row.insurance_assessment['monthly_maximum']) == 160000
        assert (await calculate_sick_from_history(db, **args)).id == row.id
        await db.commit()


@pytest.mark.parametrize('salary', [D(158000), D(180000)])
async def test_january_binding_daily_or_monthly_ceiling_stays_unresolved_without_inserting_payable_result(employee_engine, salary):
    async with AsyncSession(employee_engine, expire_on_commit=False) as db:
        company, user, _, _, leave, evidence = await setup_first_day(db, salary=salary, hire=date(2026, 1, 1))
        before = await db.scalar(select(func.count()).select_from(Sick))
        with pytest.raises(PayrollSickLeaveDerivationError, match='January'):
            await calculate_sick_from_history(db, company_id=company.id, leave_request_id=leave.id,
                                             insurance_evidence_id=evidence.id, calculated_by=user.id)
        assert await db.scalar(select(func.count()).select_from(Sick)) == before

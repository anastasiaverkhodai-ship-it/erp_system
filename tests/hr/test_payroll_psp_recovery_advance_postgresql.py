"""Automatic November advance preceding an actual recovery of Sep–Oct PIT."""
from copy import deepcopy
from datetime import date, time, datetime
from decimal import Decimal as D
from zoneinfo import ZoneInfo

import pytest
import pytest_asyncio
from sqlalchemy import select, func, text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.payroll_psp_recovery import PayrollPSPRecoveryEvent
from app.schemas.time_attendance import (
    WorkScheduleCreate, WorkScheduleDayInput, EmploymentScheduleAssignmentCreate, AttendanceCreate,
)
from app.services.time_attendance_service import (
    create_work_schedule, create_schedule_assignment, create_attendance,
)
from app.services.payroll_advance_service import generate_and_post_payroll_advance_journal
from app.services.payroll_automatic_advance_service import create_automatic_payroll_advance
from app.services.payroll_employee_balance_service import employee_payroll_balance
from test_employee_foundation import employee_engine
from test_payroll_tax_policy_corrections_postgresql import tax_engine, _install_guard_migration, _migration
from test_payroll_psp_cutover_migration_postgresql import _change
from test_payroll_psp_claims_postgresql import psp_engine
from test_payroll_income_classification_postgresql import classification_engine, minimum_month_engine
from test_payroll_psp_recovery_postgresql import recovery_engine
from test_payroll_psp_recovery_paid_postgresql import paid
from test_payroll_psp_recovery_batch_postgresql import batch_engine, seed_batch, collect_batch, PAYDAY


pytestmark = pytest.mark.asyncio
MIGRATION = 'p13advrec261212_prior_automatic_advance.py'


@pytest_asyncio.fixture
async def advance_engine(batch_engine):
    await _install_guard_migration(batch_engine, MIGRATION)
    yield batch_engine


async def post_advance(db, case, period):
    # Synthetic Sun–Thu schedule has exactly 22 shifts in November 2026.
    base = dict(company_id=case.company.id, created_by=case.creator.id)
    days = (7, 1, 2, 3, 4)
    schedule = await create_work_schedule(db, **base, data=WorkScheduleCreate(
        code='ADV', name='SYNTHETIC advance week', timezone='Europe/Kyiv',
        days=[WorkScheduleDayInput(weekday=i, is_working_day=True, start_time=time(9), end_time=time(17))
              for i in days]))
    await create_schedule_assignment(db, **base, contract_id=case.contract.id,
        data=EmploymentScheduleAssignmentCreate(work_schedule_id=schedule.id, effective_from=period.start_date))
    for day in range(1, 16):
        work_date = date(2026, 11, day)
        if work_date.isoweekday() not in days:
            continue
        times = {}
        if day == 1:
            times = dict(actual_start_at=datetime(2026,11,day,9,tzinfo=ZoneInfo('Europe/Kyiv')),
                         actual_end_at=datetime(2026,11,day,17,tzinfo=ZoneInfo('Europe/Kyiv')))
        await create_attendance(db, **base, data=AttendanceCreate(employment_contract_id=case.contract.id,
            work_date=work_date, status='present' if times else 'absent', **times))
    case.advance = await create_automatic_payroll_advance(db, **base, payroll_period_id=period.id,
        employment_contract_id=case.contract.id, bank_account_id=case.bank.id, advance_percentage=D('5'),
        payment_date=date(2026,11,18))
    assert case.advance.calculated_amount == D('1100')
    assert case.advance.paid_amount == D('847')
    case.advance_posting = await generate_and_post_payroll_advance_journal(db, **base,
        payroll_advance_id=case.advance.id)
    await db.commit()


async def test_automatic_advance_consumed_once_and_retained_after_recovery(advance_engine):
    async with AsyncSession(advance_engine, expire_on_commit=False) as db:
        c = await seed_batch(db, before_finalization=post_advance)
        original = c.advance.calculation_snapshot_json
        event = await collect_batch(db, c, '100.00')
        await db.commit()
        body = await paid(db, event)
        assert body['allocation'] == dict(gross='2900.00', pit='522.00', levy='145.00', net='2233.00')
        assert D(body['cash']) == D('2133.00')
        assert body['recovery_paid_source']['result']['settlement']['cash'] == '2133.00'
        key = f'advance:{c.advance.id}'
        source = body['recovery_paid_source']
        assert source['previous_allocations'] == [dict(source_key=key,
            allocation=dict(gross='1100.00',pit='198.00',levy='55.00',net='847.00'))]
        assert source['previous_sources'] == [dict(kind='advance',source_key=key,advance_id=c.advance.id,
                                                 journal_id=c.advance_posting.id)]
        from app.services.payroll_advance_service import reverse_payroll_advance_journal
        from app.services.payroll_psp_recovery_paid_service import read_recovery_paid_income
        review = await read_recovery_paid_income(db,company_id=c.company.id,payroll_calculation_id=c.income_id)
        assert review['status']=='COMPLETE'
        assert sum(D(row['gross_paid']) for row in review['rows']) == D('4000.00')
        assert sorted(row['source'] for row in review['rows']) == ['advance','payment']
        cid, aid, actor = c.company.id, c.advance.id, c.creator.id
        with pytest.raises(DBAPIError, match='Retained advance is bound'):
            async with db.begin_nested():
                await reverse_payroll_advance_journal(db,company_id=cid,payroll_advance_id=aid,
                    reversal_date=PAYDAY,reversed_by=actor)
        with pytest.raises(DBAPIError, match='Retained advance is bound'):
            async with db.begin_nested():
                await db.execute(text('UPDATE payroll_advances SET calculation_snapshot_json=NULL WHERE company_id=:co AND id=:aid'),
                                 dict(co=cid,aid=aid))
        conn = await db.connection()
        with pytest.raises(DBAPIError, match='Cannot remove retained recovery advance history'):
            async with conn.begin_nested():
                await _change(conn, _migration(MIGRATION).downgrade)
        await db.refresh(c.advance)
        assert c.advance.calculation_snapshot_json == original
        balance = await employee_payroll_balance(db,company_id=c.company.id,employee_id=c.employee.id,as_of=PAYDAY)
        assert balance['complete'] and balance['balances'][0]['balance'] == 0


@pytest.mark.parametrize('change',['wrong_journal','different_tax'])
async def test_database_rejects_rehashed_advance_substitution(advance_engine, monkeypatch, change):
    import app.services.payroll_psp_recovery_paid_source as sources
    original = sources.capture_recovery_paid_source
    async with AsyncSession(advance_engine, expire_on_commit=False) as db:
        c = await seed_batch(db, before_finalization=post_advance)
        cid = c.company.id

        async def forged(*args, **kwargs):
            proof = deepcopy(await original(*args, **kwargs))
            if change == 'wrong_journal':
                proof['previous_sources'][0]['journal_id'] += 1
            else:
                proof['previous_allocations'][0]['allocation'].update(pit='199.00', levy='54.00')
                proof['result']['allocation'].update(pit='521.00', levy='146.00')
                proof['result']['baseline_pit_attribution'] = '521.00'
            return proof

        monkeypatch.setattr(sources,'capture_recovery_paid_source',forged)
        with pytest.raises(DBAPIError,match='Prior advance allocation differs'):
            await collect_batch(db, c, '100.00')
            await db.commit()
        await db.rollback()
        assert await db.scalar(select(func.count()).select_from(PayrollPSPRecoveryEvent).where(
            PayrollPSPRecoveryEvent.company_id==cid)) == 0

"""Real multi-contract revisions and append-only aggregate persistence."""
import asyncio
import hashlib
import os
from datetime import date, datetime, time
from decimal import Decimal
from zoneinfo import ZoneInfo

import pytest
from sqlalchemy import select, text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine
from sqlalchemy.engine import make_url
from sqlalchemy.pool import NullPool

from test_employee_foundation import employee_engine, create
from test_employment_structure import contract
from test_payroll_source_locking import sources
from test_payroll_correction_basis_postgresql import protect
from test_payroll_correction_snapshot_concurrency_postgresql import wait_blocked
from app.models.company import Company
from app.models.employee_salary_rate import EmployeeSalaryRate
from app.models.time_attendance import WorkScheduleDay
from app.models.payroll import PayrollCalculation, PayrollPeriod
from app.models.payroll_statutory import PayrollStatutoryComponent
from app.schemas.time_attendance import EmploymentScheduleAssignmentCreate, AttendanceCreate
from app.schemas.employee_salary_rate import SalaryRateCreate
from app.schemas.payroll import PayrollPeriodCreate, PayrollInputCreate
from app.services.time_attendance_service import create_schedule_assignment, create_attendance
from app.services.employee_salary_rate_service import create_salary_rate
from app.services.payroll_period_service import create_payroll_period, finalize_payroll_period
from app.services.payroll_input_service import create_payroll_input
from app.services.payroll_calculation_service import calculate_payroll_input
from app.services.payroll_correction_source_evidence_service import capture_payroll_correction_source
from app.services.payroll_correction_recalculation_service import recalculate_minimum_wage_correction
from app.services.payroll_statutory_service import create_statutory_rate
from app.services.payroll_dated_employee_statutory import write_dated_employee_statutory_result
from app.services.payroll_regulatory_correction_snapshot_store import persist_correction_snapshot, CorrectionSnapshotError
from app.services.payroll_regulatory_correction_projection import canonical_bytes

pytestmark = [pytest.mark.asyncio, pytest.mark.skipif(os.getenv('RUN_POSTGRES_E2E') != '1', reason='Disposable PostgreSQL required')]
TABLE = 'public.payroll_regulatory_aggregate_snapshots'
QUERY = text('SELECT id, projection, projection_sha256, scope_sha256 FROM '+TABLE+' WHERE company_id=:company ORDER BY id')


async def correction_args(db, f, calc, norm, key):
    evidence = await capture_payroll_correction_source(db, company_id=f['company'],
        original_payroll_calculation_id=calc.id, request_key=key, reason='Calendar correction')
    return dict(company_id=f['company'], original_payroll_calculation_id=calc.id, calculated_by=f['actor'],
        request_key=key, reason='Calendar correction', expected_source_fingerprint_sha256=evidence['source_fingerprint_sha256'],
        corrected_minimum_wage_context=dict(full_time_norm_minutes=norm, norm_reference='Calendar corrected'))


async def seed(engine, next_norm=8800, incomplete=False, unchanged=False):
    await protect(engine)
    async with AsyncSession(engine, expire_on_commit=False) as db:
        assert (await db.scalar(text('SELECT current_database()'))).startswith('erp_r3_copy_')
        start = await db.scalar(text('SELECT COALESCE(MAX(company_id),0)+1000000 FROM '+TABLE))
        await db.execute(text("SELECT setval(pg_get_serial_sequence('companies','id'),:start,false)"),{'start':start})
        f, first, schedule = await sources(db)
        first.work_arrangement='part_time'
        rate=await db.scalar(select(EmployeeSalaryRate).where(EmployeeSalaryRate.employment_contract_id==first.id))
        rate.amount=Decimal('3000')
        for day in (await db.scalars(select(WorkScheduleDay).where(WorkScheduleDay.work_schedule_id==schedule.id))).all():
            day.end_time=time(13)
        employee=await create(db,f,number='EMP-002')
        second=await contract(db,dict(f,employee=employee.id),number='C-2',work_arrangement='part_time')
        await create_schedule_assignment(db,company_id=f['company'],contract_id=second.id,created_by=f['actor'],
            data=EmploymentScheduleAssignmentCreate(work_schedule_id=schedule.id,effective_from=second.start_date))
        await create_salary_rate(db,company_id=f['company'],created_by=f['actor'],data=SalaryRateCreate(
            employment_contract_id=second.id,rate_type='monthly',amount=Decimal('3000'),currency_code='UAH',effective_from=second.start_date))
        await db.flush()
        period=await create_payroll_period(db,company_id=f['company'],created_by=f['actor'],data=PayrollPeriodCreate(
            year=2026,month=9,start_date=date(2026,9,1),end_date=date(2026,9,30)))
        inputs=[]
        for c in (first,second):
            for day in range(1,31):
                if date(2026,9,day).weekday()>4: continue
                await create_attendance(db,company_id=f['company'],created_by=f['actor'],data=AttendanceCreate(
                    employment_contract_id=c.id,work_date=date(2026,9,day),status='present',
                    actual_start_at=datetime(2026,9,day,9,tzinfo=ZoneInfo('Europe/Kyiv')),
                    actual_end_at=datetime(2026,9,day,13,tzinfo=ZoneInfo('Europe/Kyiv'))))
            inputs.append(await create_payroll_input(db,company_id=f['company'],payroll_period_id=period.id,
                created_by=f['actor'],data=PayrollInputCreate(employment_contract_id=c.id)))
        await finalize_payroll_period(db,company_id=f['company'],payroll_period_id=period.id,finalized_by=f['actor'])
        rates={'personal_income_tax':'.18','military_levy':'.05','unified_social_contribution':'.22'}
        for component in PayrollStatutoryComponent:
            await create_statutory_rate(db,company_id=f['company'],component=component,rate=Decimal(rates[component.value]),
                effective_from=period.start_date,effective_to=None,actor_user_id=f['actor'])
        originals=[]; replacements=[]
        for index, source in enumerate(inputs):
            original=await calculate_payroll_input(db,company_id=f['company'],payroll_input_id=source.id,calculated_by=f['actor'],
                minimum_wage_context=dict(full_time_norm_minutes=10560,norm_reference='Calendar original'))
            if not (unchanged and incomplete and index == 1):
                await write_dated_employee_statutory_result(db,company_id=f['company'],payroll_calculation_id=original.id,actor_user_id=f['actor'])
            if unchanged and index == 1:
                originals.append(original)
                replacements.append(original)
                continue
            args=await correction_args(db,f,original,9600 if index==0 else 11000,'aggregate-'+str(index))
            replacement,_=await recalculate_minimum_wage_correction(db,**args)
            if not (incomplete and index==1):
                await write_dated_employee_statutory_result(db,company_id=f['company'],payroll_calculation_id=replacement.id,actor_user_id=f['actor'])
            originals.append(original); replacements.append(replacement)
        args=await correction_args(db,f,replacements[0],next_norm,'aggregate-third')
        await db.commit()
        return f,period.id,originals,replacements,args


@pytest.mark.parametrize('kind',['d1','4df'])
@pytest.mark.parametrize('next_norm',[8800,11000])
@pytest.mark.parametrize('unchanged',[False,True])
async def test_aggregate_committed_history_retry_isolation_and_immutability(employee_engine,kind,next_norm,unchanged):
    f,period,originals,replacements,args=await seed(employee_engine,next_norm,unchanged=unchanged)
    scope=dict(company_id=f['company'],payroll_period_id=period,report_kind=kind)
    async with AsyncSession(employee_engine,expire_on_commit=False) as db:
        result=await persist_correction_snapshot(db,**scope)
        assert result['created'] is True and result['snapshot_kind']=='multi_contract'
        assert result['approved_mappings']==0 and result['official_generation']=='BLOCKED'
        for statement in ('UPDATE '+TABLE+' SET projection=projection WHERE id=:id',
                          'DELETE FROM '+TABLE+' WHERE id=:id', 'TRUNCATE '+TABLE):
            with pytest.raises(DBAPIError):
                async with db.begin_nested(): await db.execute(text(statement),{'id':result['id']})
        await db.commit()
        before=(await db.execute(QUERY,{'company':f['company']})).mappings().all()
        payload=before[0]['projection']; assert len(payload['members'])==2
        financial=payload['financial_projection']
        if unchanged:
            member=next(m for m in payload['members'] if m['replacement_calculation_id']==originals[1].id)
            assert member['membership_kind']=='unchanged'
            assert member['original_calculation_id']==member['replacement_calculation_id']
            assert member['historical_calculation_ids']==[]
            assert financial['unchanged_calculation_ids']==[originals[1].id]
        pit=next(c for c in financial['components'] if c['component']=='personal_income_tax')
        assert Decimal(pit['original_base'])==sum(c.gross_amount for c in originals)
        assert Decimal(pit['replacement_base'])==sum(c.gross_amount for c in replacements)
        assert Decimal(pit['base_delta'])==sum(c.gross_amount for c in replacements)-sum(c.gross_amount for c in originals)
        for m,c in zip(payload['members'],replacements): assert m['replacement_calculation_id']==c.id
        with pytest.raises(Exception,match='company|Company|period|Period'):
            async with db.begin_nested():
                await persist_correction_snapshot(db,**dict(scope,company_id=f['other_company']))
        assert (await db.execute(QUERY,{'company':f['company']})).mappings().all()==before
        third,_=await recalculate_minimum_wage_correction(db,**args)
        await write_dated_employee_statutory_result(db,company_id=f['company'],payroll_calculation_id=third.id,actor_user_id=f['actor'])
        changed=await persist_correction_snapshot(db,**scope)
        assert changed['created'] and changed['scope_sha256']!=result['scope_sha256']
        await db.commit()
    async def retry():
        async with AsyncSession(employee_engine) as db:
            result=await persist_correction_snapshot(db,**scope); await db.commit(); return result
    retries=await asyncio.gather(retry(),retry())
    assert all(not r['created'] for r in retries) and retries[0]['id']==retries[1]['id']
    async with AsyncSession(employee_engine) as db:
        after=(await db.execute(QUERY,{'company':f['company']})).mappings().all()
        assert len(after)==2 and after[:1]==before
        financial=after[1]['projection']['financial_projection']
        assert financial['baseline_calculation_ids']==sorted([replacements[0].id,originals[1].id])
        assert financial['active_calculation_ids']==sorted([third.id,replacements[1].id])
        for row in after: assert hashlib.sha256(canonical_bytes(row['projection'])).hexdigest()==row['projection_sha256']
    # Cross-table absence is an administrative observation, not runtime access.
    admin_url = make_url(os.environ['ERP_TEST_OBSERVER_DATABASE_URL'])
    assert admin_url.database == employee_engine.url.database
    assert admin_url.database.startswith('erp_r3_copy_')
    assert admin_url.host in (None, 'localhost', '127.0.0.1')
    observer = create_async_engine(admin_url, poolclass=NullPool)
    try:
        async with observer.connect() as conn:
            await conn.execute(text('SET TRANSACTION READ ONLY'))
            assert await conn.scalar(text('SELECT current_database()')) == employee_engine.url.database
            assert await conn.scalar(text('SELECT count(*) FROM public.payroll_regulatory_correction_snapshots WHERE company_id=:company'), {'company': f['company']}) == 0
    finally:
        await observer.dispose()


@pytest.mark.parametrize('kind',['d1','4df'])
@pytest.mark.parametrize('unchanged',[False,True])
async def test_incomplete_member_prevents_entire_aggregate(employee_engine,kind,unchanged):
    f,period,_,_,_=await seed(employee_engine,incomplete=True,unchanged=unchanged)
    async with AsyncSession(employee_engine) as db:
        with pytest.raises(CorrectionSnapshotError,match='not verified'):
            await persist_correction_snapshot(db,company_id=f['company'],payroll_period_id=period,report_kind=kind)
        await db.commit()
        assert (await db.execute(QUERY,{'company':f['company']})).all()==[]


@pytest.mark.parametrize('kind',['d1','4df'])
@pytest.mark.parametrize('ordering',['first_insert','reader_first','writer_first','incomplete_writer'])
@pytest.mark.parametrize('unchanged',[False,True])
async def test_aggregate_server_observed_interleavings(employee_engine,kind,ordering,unchanged):
    f,period,originals,replacements,args=await seed(employee_engine,unchanged=unchanged)
    scope=dict(company_id=f['company'],payroll_period_id=period,report_kind=kind)
    pids=asyncio.Queue(); tasks=[]; before=[]
    async def snapshot():
        async with AsyncSession(employee_engine) as db:
            await db.execute(text("SET LOCAL statement_timeout='20000'"))
            await pids.put(await db.scalar(text('SELECT pg_backend_pid()')))
            result=await persist_correction_snapshot(db,**scope); await db.commit(); return result
    async def correction():
        async with AsyncSession(employee_engine,expire_on_commit=False) as db:
            await db.execute(text("SET LOCAL statement_timeout='20000'"))
            await pids.put(await db.scalar(text('SELECT pg_backend_pid()')))
            third,_=await recalculate_minimum_wage_correction(db,**args)
            await write_dated_employee_statutory_result(db,company_id=f['company'],payroll_calculation_id=third.id,actor_user_id=f['actor'])
            await db.commit(); return third.id
    try:
        async with AsyncSession(employee_engine,expire_on_commit=False) as holder:
            if ordering=='first_insert':
                await holder.scalar(select(Company.id).where(Company.id==f['company']).with_for_update())
                tasks=[asyncio.create_task(snapshot()) for _ in range(2)]
                for _ in tasks: await wait_blocked(employee_engine,await asyncio.wait_for(pids.get(),10))
                await holder.commit()
                results=await asyncio.wait_for(asyncio.gather(*tasks),30)
                assert results[0]['id']==results[1]['id']
                assert sorted(r['created'] for r in results)==[False,True]
            elif ordering=='reader_first':
                await persist_correction_snapshot(holder,**scope)
                before=(await holder.execute(QUERY,{'company':f['company']})).mappings().all()
                tasks=[asyncio.create_task(correction())]
                await wait_blocked(employee_engine,await asyncio.wait_for(pids.get(),10))
                await holder.commit(); third_id=await asyncio.wait_for(tasks[0],30)
                assert (await snapshot())['created']
            else:
                third,_=await recalculate_minimum_wage_correction(holder,**args); third_id=third.id
                tasks=[asyncio.create_task(snapshot())]
                await wait_blocked(employee_engine,await asyncio.wait_for(pids.get(),10))
                if ordering=='writer_first':
                    await write_dated_employee_statutory_result(holder,company_id=f['company'],payroll_calculation_id=third.id,actor_user_id=f['actor'])
                await holder.commit()
                if ordering=='incomplete_writer':
                    with pytest.raises(CorrectionSnapshotError,match='not verified'): await asyncio.wait_for(tasks[0],30)
                else: assert (await asyncio.wait_for(tasks[0],30))['created']
        async with AsyncSession(employee_engine) as db:
            rows=(await db.execute(QUERY,{'company':f['company']})).mappings().all()
            assert len(rows)=={'first_insert':1,'reader_first':2,'writer_first':1,'incomplete_writer':0}[ordering]
            if ordering=='reader_first': assert rows[:1]==before
            if ordering in ('reader_first','writer_first'):
                assert rows[-1]['projection']['financial_projection']['active_calculation_ids']==sorted([third_id,replacements[1].id])
            for row in rows:
                assert hashlib.sha256(canonical_bytes(row['projection'])).hexdigest()==row['projection_sha256']
    finally:
        for task in tasks:
            if not task.done(): task.cancel()
        await asyncio.gather(*tasks,return_exceptions=True)


@pytest.mark.parametrize('kind',['d1','4df'])
async def test_mixed_snapshot_transaction_rollback(employee_engine,kind):
    f,period,_,_,_=await seed(employee_engine,unchanged=True)
    scope=dict(company_id=f['company'],payroll_period_id=period,report_kind=kind)
    async with AsyncSession(employee_engine) as db:
        result=await persist_correction_snapshot(db,**scope)
        assert result['created']
        await db.rollback()
    async with AsyncSession(employee_engine) as db:
        assert (await db.execute(QUERY,{'company':f['company']})).all()==[]
        result=await persist_correction_snapshot(db,**scope)
        assert result['created']
        await db.commit()

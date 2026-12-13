"""Per-contract proof is reviewed with the medical change and enforced in SQL."""
import os
from datetime import date
from importlib.util import spec_from_file_location,module_from_spec
import pytest
from sqlalchemy import select,text,func
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.exc import DBAPIError
from test_employee_foundation import employee_engine
from test_payroll_sick_calendar_postgresql import install_calendar
from test_payroll_sick_contract_evidence_correction_postgresql import setup,financialize
from app.models.payroll_sick_leave import PayrollSickLeaveCalculation as Sick
from app.models.payroll_attendance_correction import PayrollAttendanceCorrectionRequest
from app.schemas.payroll_attendance_correction import AttendanceCorrectionCreate,CorrectedSickCalendar
from app.services.payroll_attendance_correction_service import request_attendance_correction,apply_attendance_correction,AttendanceCorrectionError
pytestmark=[pytest.mark.asyncio,pytest.mark.skipif(os.getenv('RUN_POSTGRES_E2E')!='1',reason='Isolated PostgreSQL required')]

def migration():
    spec=spec_from_file_location('calendar_contract_migration','alembic/versions/p13cal261207_calendar_contract_evidence.py')
    module=module_from_spec(spec);spec.loader.exec_module(module);return module

async def install(engine):
    await install_calendar(engine)
    async with engine.begin() as conn:await conn.execute(text(migration().NEW_SQL))

async def prepare(db):
    company,user,peer,own,p1,p2,mapping,_=await setup(db)
    originals=await financialize(db,company,user,(peer,own))
    data=AttendanceCorrectionCreate(calculation_id=originals[1][0].id,correction_date=date(2026,10,31),request_key='contract-calendar',
        reason='SYNTHETIC independently reviewed medical duration correction',document_reference='SYNTHETIC medical issuer decision',
        sick_calendar=dict(original_sick_id=own.id,insurance_evidence_id=p2.id,insurance_evidence_by_contract=mapping,
            start_date=p2.case_start,end_date=date(2026,9,30),medical_document_reference='SYNTHETIC revised certificate'))
    return company,user,peer,own,p1,p2,mapping,data

async def test_calendar_correction_preserves_per_contract_proofs_and_old_orders(employee_engine):
    await install(employee_engine)
    async with AsyncSession(employee_engine,expire_on_commit=False) as db:
        company,user,peer,own,p1,p2,mapping,data=await prepare(db)
        request=await request_attendance_correction(db,company_id=company.id,actor_id=user.id,data=data)
        assert request.payload['sick_calendar']['insurance_evidence_by_contract']=={str(k):v for k,v in mapping.items()}
        with pytest.raises(AttendanceCorrectionError,match='Independent'):
            await apply_attendance_correction(db,company_id=company.id,request_id=request.id,actor_id=user.id)
        app=await apply_attendance_correction(db,company_id=company.id,request_id=request.id,actor_id=p2.reviewed_by)
        await db.execute(text('SET CONSTRAINTS ALL IMMEDIATE'))
        assert (await apply_attendance_correction(db,company_id=company.id,request_id=request.id,actor_id=p2.reviewed_by)).id==app.id
        for original,proof,amount in ((peer,p1,280),(own,p2,750)):
            replacement=await db.scalar(select(Sick).where(Sick.supersedes_id==original.id))
            assert replacement.insurance_evidence_id==proof.id and replacement.sick_pay_amount==amount
            assert replacement.insurance_assessment['calendar_request_id']==request.id
        assert peer.sick_pay_amount==560 and own.sick_pay_amount==3500
        from app.models.leave_request import LeaveRequest
        original_order=await db.get(LeaveRequest,own.leave_request_id)
        assert original_order.end_date==date(2026,10,4)
        company_id=company.id;await db.rollback()
        assert await db.scalar(text('SELECT count(*) FROM companies WHERE id=:id'),{'id':company_id})==0

@pytest.mark.parametrize('defect',['missing','swapped','target'])
async def test_calendar_request_rejects_mismatched_map_before_review(employee_engine,defect):
    await install(employee_engine)
    async with AsyncSession(employee_engine,expire_on_commit=False) as db:
        company,user,peer,own,p1,p2,mapping,data=await prepare(db)
        if defect=='missing':mapping.pop(peer.employment_contract_id)
        if defect=='swapped':mapping[peer.employment_contract_id]=p2.id
        if defect=='target':mapping[own.employment_contract_id]=p1.id
        data.sick_calendar.insurance_evidence_by_contract=mapping
        with pytest.raises(ValueError):
            await request_attendance_correction(db,company_id=company.id,actor_id=user.id,data=data)
        assert await db.scalar(select(func.count()).select_from(PayrollAttendanceCorrectionRequest))==0

async def test_sql_review_guard_rejects_wrong_contract_proof_after_service_validation(employee_engine,monkeypatch):
    await install(employee_engine)
    import app.services.payroll_sick_replacement_source_service as service
    async with AsyncSession(employee_engine,expire_on_commit=False) as db:
        company,user,peer,own,p1,p2,mapping,data=await prepare(db)
        request=await request_attendance_correction(db,company_id=company.id,actor_id=user.id,data=data)
        calculate=service.calculate_sick_from_history
        primary_id=peer.employment_contract_id;wrong_id=p2.id
        async def forged(*args,**kwargs):
            row,sources=await calculate(*args,**kwargs)
            if row.employment_contract_id==primary_id:row.insurance_evidence_id=wrong_id
            return row,sources
        monkeypatch.setattr(service,'calculate_sick_from_history',forged)
        before=await db.scalar(select(func.count()).select_from(Sick))
        with pytest.raises(DBAPIError,match='Medical calendar requires completed independent financial review'):
            async with db.begin_nested():
                await apply_attendance_correction(db,company_id=company.id,request_id=request.id,actor_id=p2.reviewed_by)
                await db.execute(text('SET CONSTRAINTS ALL IMMEDIATE'))
        assert await db.scalar(select(func.count()).select_from(Sick))==before

async def test_legacy_calendar_payload_remains_byte_compatible():
    values=dict(original_sick_id=1,insurance_evidence_id=2,start_date='2026-09-28',end_date='2026-09-30',medical_document_reference='SYNTHETIC old request')
    assert CorrectedSickCalendar(**values).model_dump(mode='json')==values


from payroll_migrated_evidence_fixtures import migrated_evidence_engine

@pytest.mark.parametrize('migrated_evidence_engine',['calendar_contract_insurance'],indirect=True)
async def test_calendar_contract_review_with_real_runtime_role(migrated_evidence_engine):
    async with AsyncSession(migrated_evidence_engine,expire_on_commit=False) as db:
        assert await db.scalar(text('SELECT current_user'))=='erp_user'
        company,user,peer,own,p1,p2,mapping,data=await prepare(db)
        request=await request_attendance_correction(db,company_id=company.id,actor_id=user.id,data=data)
        app=await apply_attendance_correction(db,company_id=company.id,request_id=request.id,actor_id=p2.reviewed_by)
        await db.execute(text('SET CONSTRAINTS ALL IMMEDIATE'))
        assert (await apply_attendance_correction(db,company_id=company.id,request_id=request.id,actor_id=p2.reviewed_by)).id==app.id
        for original,proof,amount in ((peer,p1,280),(own,p2,750)):
            replacement=await db.scalar(select(Sick).where(Sick.supersedes_id==original.id))
            assert replacement.insurance_evidence_id==proof.id and replacement.sick_pay_amount==amount
        company_id=company.id
        await db.rollback()
        assert await db.scalar(text('SELECT count(*) FROM companies WHERE id=:id'),{'id':company_id})==0

async def test_calendar_contract_migration_roundtrip_preserves_review():
    import re
    from sqlalchemy.engine import make_url
    from sqlalchemy.ext.asyncio import create_async_engine
    from sqlalchemy.pool import NullPool
    from alembic.migration import MigrationContext
    from alembic.operations import Operations
    runtime=make_url(os.environ['DATABASE_URL'])
    owner=make_url(os.environ['ERP_TEST_OBSERVER_DATABASE_URL'])
    assert re.fullmatch(r'erp_r3_copy_[0-9a-f]{16}',runtime.database or '')
    assert owner.database==runtime.database and owner.username=='anastasia'
    if "host" in runtime.query:
        from payroll_migrated_evidence_fixtures import require_private_socket
        require_private_socket(runtime, owner)
    else:
        assert runtime.host in ('localhost','127.0.0.1','::1')
        assert owner.host in (None,'localhost','127.0.0.1','::1')
    engine=create_async_engine(owner,poolclass=NullPool)
    mod=migration()
    async def change(conn,operation):
        def execute(sync):
            with Operations.context(MigrationContext.configure(sync)):operation()
        await conn.run_sync(execute)
    async def definition(conn):
        return await conn.scalar(text("SELECT pg_get_functiondef('erp_sick_calendar_review()'::regprocedure)"))
    try:
        async with engine.connect() as conn:
            tx=await conn.begin()
            try:
                before=await definition(conn)
                assert 'insurance_evidence_by_contract' in before
                await change(conn,mod.downgrade)
                assert 'insurance_evidence_by_contract' not in await definition(conn)
                await change(conn,mod.upgrade)
                assert await definition(conn)==before
                await change(conn,mod.upgrade)
                assert await definition(conn)==before
                async with AsyncSession(bind=conn,expire_on_commit=False) as db:
                    company,user,peer,own,p1,p2,mapping,data=await prepare(db)
                    request=await request_attendance_correction(db,company_id=company.id,actor_id=user.id,data=data)
                    with pytest.raises(DBAPIError,match='Contract-specific medical review evidence must be preserved'):
                        async with conn.begin_nested():await change(conn,mod.downgrade)
                    assert await definition(conn)==before
                    assert (await db.get(PayrollAttendanceCorrectionRequest,request.id)).payload['sick_calendar']['insurance_evidence_by_contract']=={str(k):v for k,v in mapping.items()}
                    company_id=company.id
            finally:await tx.rollback()
        async with engine.connect() as conn:
            assert await conn.scalar(text('SELECT count(*) FROM companies WHERE id=:id'),{'id':company_id})==0
    finally:await engine.dispose()

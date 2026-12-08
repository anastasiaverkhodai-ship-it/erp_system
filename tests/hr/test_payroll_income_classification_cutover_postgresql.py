"""Actual pre-PSP paid date-only history gains additive classification.

SYNTHETIC business data. Uses retained actual historical writers and transactional
migration DDL, with no disabled guard or edited financial/date history. Serial.
"""
import hashlib,json,os
from contextlib import contextmanager
from datetime import date
from decimal import Decimal as D
from importlib.machinery import SourceFileLoader
from importlib.util import module_from_spec,spec_from_loader
from pathlib import Path
from unittest.mock import patch
import pytest
from sqlalchemy import select,text
from sqlalchemy.ext.asyncio import AsyncSession,create_async_engine
from sqlalchemy.pool import NullPool
from test_payroll_psp_cutover_migration_postgresql import (_urls,_migration,_change,_pristine_psp,
    _identity,_old_mappers,_historical_python,_history,_schema,_acl,_head,REVISION)
from test_payroll_income_classification_postgresql import seed,body,financial_setup
from app.models.payroll import PayrollCalculationLine as Line
from app.models.payroll_statutory import PayrollStatutoryResult as Result
from app.schemas.payroll_tax_policy_correction import TaxPolicyCorrectionCreate
from app.services.payroll_tax_policy_correction_service import request_tax_policy_correction,apply_tax_policy_correction
from app.services.payroll_income_classification_service import request_income_classification,review_income_classification,approved_income_classification

pytestmark=[pytest.mark.asyncio,pytest.mark.skipif(os.getenv('RUN_POSTGRES_E2E')!='1',reason='Actual migrated disposable PostgreSQL required')]


@contextmanager
def historical_dates():
    import app.services.payroll_income_dates_service as dates
    base=Path(__file__).parent/'fixtures'/'income_classification_pre_extension'
    path=base/'pre_classification_income_dates_service.py.txt'
    assert hashlib.sha256(path.read_bytes()).hexdigest()==json.loads((base/'sha256.json').read_text())[path.name]
    loader=SourceFileLoader('retained_pre_classification_income_dates',str(path))
    spec=spec_from_loader(loader.name,loader);module=module_from_spec(spec);loader.exec_module(module)
    with patch.object(dates,'approved_income_days',module.approved_income_days):yield


async def test_actual_paid_date_only_history_classification_and_correction_preserve_legacy_records():
    runtime_url,owner_url=_urls();owner=create_async_engine(owner_url,poolclass=NullPool);migration=_migration()
    try:
        async with owner.connect() as conn:
            await _identity(conn,owner_url.database,'anastasia');await _pristine_psp(conn)
            for table in ('payroll_income_classification_requests','payroll_income_classification_reviews'):
                assert await conn.scalar(text('SELECT count(*) FROM '+table))==0
            schema,acl=await _schema(conn),await _acl(conn);await conn.rollback();outer=await conn.begin()
            try:
                await _change(conn,migration.downgrade)
                mapper_registry,old_result,old_line=await _old_mappers(conn)
                try:
                    with _historical_python(old_result,old_line) as old,historical_dates():
                        async with AsyncSession(bind=conn,expire_on_commit=False,join_transaction_mode='create_savepoint') as db:
                            case=await seed(db,dated=True,claim=False)
                            await old['payroll_statutory_service'].calculate_payroll_statutory_result(db,company_id=case.company.id,
                                payroll_calculation_id=case.calculations[0].id,actor_user_id=case.creator.id)
                            await financial_setup(db,case,paid=True)
                            values=dict(company=case.company.id,creator=case.creator.id,reviewer=case.reviewer.id,
                                calculation=case.calculations[0].id,line=case.line.id,net=str(case.results[0].net_amount))
                            await db.execute(text('SET CONSTRAINTS ALL IMMEDIATE'));await db.execute(text('SET CONSTRAINTS ALL DEFERRED'))
                            await db.commit()
                finally:mapper_registry.dispose()
                before=await _history(conn,values['company'])
                date_history=await conn.scalar(text('SELECT jsonb_agg(to_jsonb(r) ORDER BY id)::text FROM payroll_income_date_requests r WHERE company_id=:company'),values)
                await _change(conn,migration.upgrade)
                assert await _history(conn,values['company'])==before
                async with AsyncSession(bind=conn,expire_on_commit=False,join_transaction_mode='create_savepoint') as db:
                    request=await request_income_classification(db,company_id=values['company'],actor_id=values['creator'],data=dict(
                        line_id=values['line'],request_key='SYNTHETIC-OLD-PAID-CLASS',classification='ordinary_salary',
                        document_reference='SYNTHETIC retained original salary correction order',dates=None))
                    review=await review_income_classification(db,company_id=values['company'],request_id=request.id,actor_id=values['reviewer'])
                    data=TaxPolicyCorrectionCreate(calculation_id=values['calculation'],request_key='SYNTHETIC-OLD-CLASS-USC',
                        reason='SYNTHETIC reviewed USC correction with additive classification',correction_date=date(2026,10,28),
                        evidence_reference='SYNTHETIC retained USC correction order',evidence_date=date(2026,10,27),changes=dict(profiles=[],rules=[
                            dict(component='unified_social_contribution',employment_kind='primary',base_mode='gross',maximum_base_amount=15000,
                                rule_code='SYNTHETIC-OLD-CLASS-CEILING',rule_version='1',effective_from=date(2026,9,1),effective_to=date(2026,9,30))]))
                    tax_request=await request_tax_policy_correction(db,company_id=values['company'],data=data,actor_id=values['creator'])
                    app=await apply_tax_policy_correction(db,company_id=values['company'],request_id=tax_request.id,actor_id=values['reviewer'])
                    replacement=await db.scalar(select(Line).where(Line.company_id==values['company'],Line.payroll_calculation_id==app.payroll_calculation_ids[0],Line.line_type=='manual_adjustment'))
                    _,proof=await approved_income_classification(db,company_id=values['company'],line=replacement)
                    assert proof['review']['id']==review.id and proof['lineage_ids']==[replacement.id,values['line']]
                    old=await db.scalar(select(Result).where(Result.payroll_calculation_id==values['calculation']))
                    assert old.psp_legacy_accepted and old.net_amount==D(values['net'])
                    from app.services.payroll_sick_settlement_service import sick_settlement_summary
                    balance=await sick_settlement_summary(db,company_id=values['company'],calculation_id=app.payroll_calculation_ids[0],as_of=date(2026,10,28))
                    assert balance['employee_settled']==D(values['net']) and balance['employee_due']==0
                    await db.execute(text('SET CONSTRAINTS ALL IMMEDIATE'));await db.commit()
                after=await _history(conn,values['company'])
                assert all(all(row in json.loads(after[table]) for row in json.loads(rows)) for table,rows in before.items())
                assert await conn.scalar(text('SELECT jsonb_agg(to_jsonb(r) ORDER BY id)::text FROM payroll_income_date_requests r WHERE company_id=:company'),values)==date_history
            finally:await outer.rollback()
            assert await _schema(conn)==schema and await _acl(conn)==acl and await _head(conn)==[REVISION]
    finally:await owner.dispose()

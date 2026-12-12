"""SYNTHETIC private records, real PostgreSQL append-only guards and sources."""
import asyncio
import os
from copy import deepcopy
from datetime import date
from hashlib import sha256
from types import SimpleNamespace as Row
from unittest.mock import patch
from uuid import uuid4
import pytest
import pytest_asyncio
from alembic import op
from sqlalchemy import select, text, update, delete, func
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from test_employee_foundation import employee_engine
from test_payroll_tax_policy_corrections_postgresql import tax_engine, _install_guard_migration
from test_payroll_psp_claims_postgresql import psp_engine, setup_case
from test_payroll_personnel_reporting_facts import body
# Register the existing D5 evidence model before the isolated metadata is built.
from app.models.payroll_d5_professional_evidence import PayrollD5ProfessionalEvidence
from app.models.payroll_personnel_reporting_fact import PayrollPersonnelReportingFact as Fact, PayrollPersonnelReportingFactReview as Review
from app.models.employment_event import EmploymentEvent
from app.models.employee import Employee
from app.schemas.payroll_personnel_reporting_fact import PersonnelReportingFactCreate
from app.services.payroll_personnel_reporting_fact_service import (
    create_personnel_reporting_fact, review_personnel_reporting_fact, load_personnel_reporting_facts,
    get_personnel_fact, personnel_fact_response, fact_snapshot, PersonnelFactError,
)
from app.services.payroll_regulatory_personnel_fact_binding import (
    bind_personnel_to_d1_sources,bind_personnel_to_d5_event,bind_personnel_to_d6_sources,
)
from app.services.payroll_tax_policy_correction_source import source_hash

pytestmark=[pytest.mark.asyncio,pytest.mark.skipif(os.getenv('RUN_POSTGRES_E2E')!='1',reason='Disposable PostgreSQL required')]
MIGRATION='p13persfact261208_personnel_reporting_facts.py'


@pytest_asyncio.fixture
async def personnel_engine(psp_engine):
    execute=op.execute
    def isolated(statement,*args,**kwargs):
        sql=str(statement).strip()
        # Metadata owns the two exact test tables and index; actual source,
        # independent-review and immutability triggers are installed unchanged.
        if sql.startswith(('CREATE TABLE payroll_personnel_reporting_facts',
            'CREATE TABLE payroll_personnel_reporting_fact_reviews','CREATE INDEX ix_personnel_fact_scope')):return None
        if sql.startswith(('GRANT ','REVOKE ')):return None
        return execute(statement,*args,**kwargs)
    with patch.object(op,'execute',isolated):await _install_guard_migration(psp_engine,MIGRATION)
    yield psp_engine


async def create(db,case,values=None,content=None):
    return await create_personnel_reporting_fact(db,company_id=case.company.id,employee_id=case.employee.id,
        data=PersonnelReportingFactCreate.model_validate(values or body()),actor_id=case.creator.id,content_bytes=content)


async def review(db,case,fact,decision='approved',actor=None):
    return await review_personnel_reporting_fact(db,company_id=case.company.id,employee_id=case.employee.id,
        fact_id=fact.id,data=dict(decision=decision,review_reference='SYNTHETIC independent comparison with the original document'),
        actor_id=actor or case.reviewer.id)


async def resolve(db,case,**changes):
    args=dict(company_id=case.company.id,employee_id=case.employee.id,date_from=date(2026,9,1),
        date_to=date(2026,9,30),required_kinds=('citizenship',))
    args.update(changes);return await load_personnel_reporting_facts(db,**args)


@pytest.mark.parametrize('digital',[False,True])
async def test_real_document_independent_review_exact_retry_and_no_default_citizenship(personnel_engine,digital):
    async with AsyncSession(personnel_engine,expire_on_commit=False) as db:
        case=await setup_case(db);values=body();content=None
        if digital:
            content=b'SYNTHETIC private identity copy; not a genuine employee document'
            values['document'].update(source_kind='uploaded_copy',archive_reference=None,content_media_type='text/plain')
        fact=await create(db,case,values,content)
        assert fact.document_sha256==(sha256(content).hexdigest() if digital else None)
        assert fact.document_size==(len(content) if digital else 0)
        with pytest.raises(PersonnelFactError,match='PENDING'):await resolve(db,case)
        with pytest.raises(PersonnelFactError,match='INDEPENDENT'):await review(db,case,fact,actor=case.creator.id)
        approved=await review(db,case,fact);await db.commit()
        bound=await resolve(db,case)
        assert bound['facts']['citizenship']['value'] is False
        assert bound['facts']['citizenship']['proofs'][0]['review']['id']==approved.id
        assert bound['official_generation']=='BLOCKED' and not bound['statutory_mapping_approved']
        assert 'document_content' not in bound['facts']['citizenship']['proofs'][0]['fact']
        public=await personnel_fact_response(db,fact)
        assert 'document_content' not in public and public['document_content_available']==digital
        assert (await create(db,case,values,content)).id==fact.id
        assert (await review(db,case,fact)).id==approved.id
        assert (await get_personnel_fact(db,company_id=case.company.id,employee_id=case.employee.id,fact_id=fact.id)).document_content==content


async def test_pending_supersession_blocks_old_facts_then_replaces_without_rewriting_history(personnel_engine):
    async with AsyncSession(personnel_engine,expire_on_commit=False) as db:
        case=await setup_case(db);original=await create(db,case,body(value=True));await review(db,case,original);await db.commit()
        retained=deepcopy(fact_snapshot(original));old_binding=await resolve(db,case)
        correction=body(value=False,request_key='SYNTHETIC-corrected-fact',supersedes_id=original.id,
            correction_reason='SYNTHETIC corrected documentary citizenship fact')
        second=await create(db,case,correction)
        with pytest.raises(PersonnelFactError,match='PENDING'):await resolve(db,case)
        with pytest.raises(PersonnelFactError,match='PENDING'):
            await create(db,case,dict(correction,request_key='SYNTHETIC-competing-fact'))
        await review(db,case,second);await db.commit()
        assert (await resolve(db,case))['facts']['citizenship']['value'] is False
        assert old_binding['facts']['citizenship']['value'] is True
        assert fact_snapshot(await get_personnel_fact(db,company_id=case.company.id,employee_id=case.employee.id,fact_id=original.id))==retained
        assert (await create(db,case,body(value=True))).id==original.id
        with pytest.raises(PersonnelFactError,match='CURRENT_APPROVED'):
            await create(db,case,dict(correction,request_key='SYNTHETIC-stale-parent'))


async def test_stale_native_identity_cannot_be_approved_but_can_be_independently_rejected(personnel_engine):
    async with AsyncSession(personnel_engine,expire_on_commit=False) as db:
        case=await setup_case(db);fact=await create(db,case);original=deepcopy(fact_snapshot(fact))
        case.employee.last_name='SYNTHETIC corrected native spelling';await db.flush()
        with pytest.raises(PersonnelFactError,match='SOURCE_CHANGED'):await review(db,case,fact)
        refused=await review(db,case,fact,'rejected');await db.commit()
        assert refused.decision=='rejected' and fact_snapshot(fact)==original
        replacement=await create(db,case,body(request_key='SYNTHETIC-source-corrected'))
        await review(db,case,replacement);await db.commit()
        assert (await resolve(db,case))['facts']['citizenship']['proofs'][0]['fact']['id']==replacement.id
        assert (await create(db,case)).id==fact.id  # Historical exact retry never recaptures changed live identity.


@pytest.mark.parametrize('same_value',[False,True])
async def test_actual_dated_coverage_requires_no_gap_and_changed_values_need_split_rows(personnel_engine,same_value):
    async with AsyncSession(personnel_engine,expire_on_commit=False) as db:
        case=await setup_case(db)
        first=await create(db,case,body(value=True,valid_from='2026-09-01',valid_to='2026-09-15'))
        await review(db,case,first)
        with pytest.raises(PersonnelFactError,match='COMPLETE_NONOVERLAPPING'):await resolve(db,case)
        second=await create(db,case,body(request_key='SYNTHETIC-next-interval',value=same_value,
            valid_from='2026-09-16',valid_to='2026-09-30'))
        await review(db,case,second);await db.commit()
        if same_value:
            bound=await resolve(db,case);assert len(bound['facts']['citizenship']['proofs'])==2
        else:
            with pytest.raises(PersonnelFactError,match='SPLIT_REPORT_ROWS'):await resolve(db,case)
            assert (await resolve(db,case,date_to=date(2026,9,15)))['facts']['citizenship']['value'] is True


async def test_cross_company_and_employee_fact_access_is_scoped(personnel_engine):
    async with AsyncSession(personnel_engine,expire_on_commit=False) as db:
        case=await setup_case(db);other=await setup_case(db);fact=await create(db,case)
        for company,employee in [(other.company.id,case.employee.id),(case.company.id,other.employee.id)]:
            with pytest.raises(PersonnelFactError,match='NOT_FOUND'):
                await get_personnel_fact(db,company_id=company,employee_id=employee,fact_id=fact.id)
            with pytest.raises(PersonnelFactError,match='NOT_FOUND'):
                await review_personnel_reporting_fact(db,company_id=company,employee_id=employee,fact_id=fact.id,
                    data=dict(decision='approved',review_reference='SYNTHETIC cross-scope attempt'),actor_id=other.reviewer.id)
        assert await db.scalar(select(Review.id).where(Review.company_id==case.company.id)) is None


async def test_raw_sql_self_review_and_mutating_retained_history_are_rejected(personnel_engine):
    async with AsyncSession(personnel_engine,expire_on_commit=False) as db:
        case=await setup_case(db);fact=await create(db,case)
        with pytest.raises(DBAPIError,match='independent actor'):
            async with db.begin_nested():
                db.add(Review(company_id=case.company.id,fact_id=fact.id,decision='approved',reviewed_by=case.creator.id,
                    review_reference='SYNTHETIC direct self approval',reviewed_fingerprint=fact.fingerprint,reviewed_source_sha256=fact.source_sha256))
                await db.flush()
        approved=await review(db,case,fact);await db.commit()
        for statement in [update(Fact).where(Fact.id==fact.id).values(document_sha256='0'*64),
                delete(Fact).where(Fact.id==fact.id),update(Review).where(Review.id==approved.id).values(decision='rejected'),
                delete(Review).where(Review.id==approved.id),text('TRUNCATE payroll_personnel_reporting_fact_reviews')]:
            with pytest.raises(DBAPIError):
                async with db.begin_nested():await db.execute(statement)
        assert (await resolve(db,case))['facts']['citizenship']['value'] is False


@pytest.mark.parametrize('tamper,reason',[('bytes','actual bytes'),('value','inconsistent'),('source','actual native')])
async def test_raw_sql_cannot_forge_document_value_or_native_subject_even_with_new_hashes(personnel_engine,tamper,reason):
    async with AsyncSession(personnel_engine,expire_on_commit=False) as db:
        case=await setup_case(db);values=body()
        values['document'].update(source_kind='uploaded_copy',archive_reference=None,content_media_type='text/plain')
        fact=await create(db,case,values,b'SYNTHETIC original private personnel evidence')
        clone={column.name:deepcopy(getattr(fact,column.name)) for column in Fact.__table__.columns
            if column.name not in {'id','created_at'}}
        clone['request_key']=clone['payload']['request_key']='SYNTHETIC-forged-'+tamper
        if tamper=='bytes':
            clone['document_content']=b'SYNTHETIC replaced private document'
            clone['document_size']=clone['payload']['document']['content_size']=len(clone['document_content'])
        elif tamper=='value':clone['payload']['value']='false'
        else:clone['source_snapshot']['employee']['tax_number']='9999999999'
        clone['fingerprint']=source_hash(clone['payload']);clone['source_sha256']=source_hash(clone['source_snapshot'])
        with pytest.raises(DBAPIError,match=reason):
            async with db.begin_nested():
                db.add(Fact(**clone));await db.flush()
        assert await db.scalar(select(func.count(Fact.id)).where(Fact.company_id==case.company.id))==1


async def test_concurrent_exact_creation_and_review_are_one_history_record(personnel_engine):
    async with AsyncSession(personnel_engine,expire_on_commit=False) as db:
        case=await setup_case(db);await db.commit()
        ids=(case.company.id,case.employee.id,case.creator.id,case.reviewer.id)
    factory=async_sessionmaker(personnel_engine,expire_on_commit=False)
    async def create_once():
        async with factory() as db:
            row=await create_personnel_reporting_fact(db,company_id=ids[0],employee_id=ids[1],data=body(),actor_id=ids[2])
            await db.commit();return row.id
    created=await asyncio.wait_for(asyncio.gather(create_once(),create_once(),create_once()),30)
    assert len(set(created))==1
    async def review_once():
        async with factory() as db:
            row=await review_personnel_reporting_fact(db,company_id=ids[0],employee_id=ids[1],fact_id=created[0],
                data=dict(decision='approved',review_reference='SYNTHETIC concurrent actual review'),actor_id=ids[3])
            await db.commit();return row.id
    reviewed=await asyncio.wait_for(asyncio.gather(review_once(),review_once()),30)
    assert len(set(reviewed))==1
    async with factory() as db:
        assert await db.scalar(select(func.count(Fact.id)).where(Fact.company_id==ids[0]))==1
        assert await db.scalar(select(func.count(Review.id)).where(Review.company_id==ids[0]))==1


async def test_outer_transaction_rollback_retains_no_partial_independent_review(personnel_engine):
    async with AsyncSession(personnel_engine,expire_on_commit=False) as db:
        case=await setup_case(db);company=case.company.id;await db.commit()
        with pytest.raises(RuntimeError,match='SYNTHETIC'):
            async with db.begin_nested():
                fact=await create(db,case);await review(db,case,fact)
                raise RuntimeError('SYNTHETIC outer operation failed')
        assert await db.scalar(select(Fact.id).where(Fact.company_id==company)) is None
        assert await db.scalar(select(Review.id).where(Review.company_id==company)) is None


async def test_existing_d6_workflow_keeps_live_hr_gate_and_binds_documented_foreign_citizenship(personnel_engine):
    from test_payroll_regulatory_readiness_postgresql import seed
    from test_payroll_d6_evidence_postgresql import request as d6_request,reviewer_id,approve as approve_d6
    from app.services.payroll_d6_evidence_service import create_evidence
    from app.services.payroll_regulatory_d5_d6_workflow import project_reviewed_d6_physical_candidates
    async with AsyncSession(personnel_engine,expire_on_commit=False) as db:
        company,creator,contract,calc,*_=await seed(db)
        reviewer=Row(id=await reviewer_id(db,company,creator))
        case=Row(company=company,creator=creator,contract=contract,reviewer=reviewer,
            employee=await db.get(Employee,contract.employee_id))
        data=d6_request(contract,calc,'SYNTHETIC-native-D6');data.intervals[0].basis_code_candidate='ЗПЗ013А1'
        evidence=await create_evidence(db,company_id=company.id,actor_id=creator.id,data=data)
        await approve_d6(db,company,reviewer.id,evidence)
        native=await project_reviewed_d6_physical_candidates(db,company_id=company.id,payroll_period_id=calc.payroll_period_id)
        with pytest.raises(PersonnelFactError,match='COMPLETE_NONOVERLAPPING'):
            await bind_personnel_to_d6_sources(db,company_id=company.id,payroll_period_id=calc.payroll_period_id)
        fact=await create(db,case);await review(db,case,fact);await db.commit()
        out=await bind_personnel_to_d6_sources(db,company_id=company.id,payroll_period_id=calc.payroll_period_id)
        assert out['rows'][0]['values']['citizenship']==0
        assert 'citizenship' not in out['rows'][0]['missing_required_fields']
        assert out['rows'][0]['source_proof']['live_hr_binding_sha256']==native['rows'][0]['source_proof']['live_hr_binding_sha256']
        assert 'D6_BASIS_CODE_NORMATIVE_MAPPING' in out['rows'][0]['unresolved_dependencies']
        assert out['native_projection']==native and not out['statutory_mapping_approved']


async def d5_setup(db):
    # Native HR intake is established before any payroll is calculated. The
    # older generic D5 fixture mutates a contract after freezing PSP sources.
    from test_employment_structure import setup as hr_setup, contract as hr_contract
    from test_employment_events import event as hr_event
    from app.models.company import Company
    from app.models.user import User
    from app.models.position import Position
    from app.services.employment_event_service import create_employment_event
    f=await hr_setup(db)
    contract=await hr_contract(db,f)
    company=await db.get(Company,f['company']);creator=await db.get(User,f['actor'])
    employee=await db.get(Employee,contract.employee_id)
    employee.tax_number='1234567890'
    event=await create_employment_event(db,company_id=company.id,contract_id=contract.id,
        data=hr_event('hire',contract.start_date,'SYNTHETIC-D5-NATIVE-HIRE'),created_by=creator.id)
    position=await db.get(Position,contract.position_id)
    evidence=PayrollD5ProfessionalEvidence(company_id=company.id,employee_id=employee.id,
        employment_contract_id=contract.id,employment_event_id=event.id,position_id=position.id,
        effective_from=event.effective_date,effective_to=None,documented_on=event.effective_date,
        professional_name='SYNTHETIC verified profession',profession_code='2419.2',
        position_name=position.name,employment_category='primary',
        evidence_reference='SYNTHETIC actual profession source for candidate review',
        request_key='SYNTHETIC-D5-NATIVE-EVIDENCE',created_by=creator.id)
    db.add(evidence);await db.flush()
    return company,creator,contract,employee,event,evidence


async def test_existing_d5_profession_and_event_sources_receive_actual_workplace_creation_date(personnel_engine):
    async with AsyncSession(personnel_engine,expire_on_commit=False) as db:
        company,creator,contract,employee,event,_=await d5_setup(db)
        from app.models.user import User
        reviewer=User(email='synthetic-d5-review-'+uuid4().hex+'@example.invalid',
            password_hash='SYNTHETIC',first_name='Independent',last_name='Reviewer',is_active=True)
        db.add(reviewer);await db.flush()
        case=Row(company=company,creator=creator,contract=contract,employee=employee,reviewer=reviewer)
        day=event.effective_date.isoformat()
        citizenship_values=body(valid_from=day,valid_to=day)
        citizenship_values['document'].update(issued_on=day,received_on=day)
        citizenship=await create(db,case,citizenship_values);await review(db,case,citizenship)
        values=body(request_key='SYNTHETIC-new-workplace',fact_kind='new_workplace',value=True,
            workplace_created_on=day,valid_from=day,valid_to=day,
            employment_contract_id=contract.id,employment_event_id=event.id)
        values['document'].update(document_kind='workplace_record',issued_on=day,received_on=day)
        workplace=await create(db,case,values);await review(db,case,workplace);await db.commit()
        out=await bind_personnel_to_d5_event(db,company_id=company.id,employment_event_id=event.id)
        assert out['values']['citizenship']==0 and out['values']['workplace_created_on']==event.effective_date.isoformat()
        assert out['native_event_projection']['candidate']['fields']['14']=='2419.2'
        assert out['native_event_projection']['classifier_legally_approved'] is False


async def test_existing_d1_financial_and_dated_sources_keep_totals_while_binding_personnel_facts(personnel_engine):
    from test_payroll_psp_monthly_postgresql import seed_month,assess
    async with AsyncSession(personnel_engine,expire_on_commit=False) as db:
        case=await seed_month(db)
        case.employee.tax_number='1234567890'
        case.company.edrpou='12345678'
        event=EmploymentEvent(company_id=case.company.id,employment_contract_id=case.contract.id,event_type='hire',
            effective_date=case.contract.start_date,order_date=case.contract.start_date,order_number='SYNTHETIC native hire order',
            reason='SYNTHETIC persisted hire source',request_key='SYNTHETIC-hire-source',before_state={},after_state={},
            request_payload={},created_by=case.creator.id)
        db.add(event);await db.flush()
        await assess(db,case,case.calculations[0])
        for kind,value in [('citizenship',True),('gender','Ж'),('nonfixed_work_time',False),('new_workplace',False)]:
            values=body(request_key='SYNTHETIC-'+kind,fact_kind=kind,value=value)
            if kind in {'new_workplace','nonfixed_work_time'}:
                values['employment_contract_id']=case.contract.id
                values['document']['document_kind']='employment_order'
            if kind=='new_workplace':values['employment_event_id']=event.id
            fact=await create(db,case,values);await review(db,case,fact)
        await db.commit()
        out=await bind_personnel_to_d1_sources(db,company_id=case.company.id,payroll_period_id=case.period.id)
        assert out['rows'][0]['values']=={'citizenship':1,'gender':'Ж','new_workplace':0,'nonfixed_work_time':0}
        assert out['native_financial_review']['employer_contribution_total']=='880.00'
        assert out['native_dated_review']['d1_financial_reconciliation']=='PASS'
        assert out['official_generation']=='BLOCKED' and not db.new and not db.dirty

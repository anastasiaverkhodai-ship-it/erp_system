"""Actual synthetic native PSP -> full-company source -> immutable internal XML.

Uses the isolated existing native fixture and real deployed artifact triggers.
No legal approval, production role acceptance, or filed declaration is implied.
"""
import asyncio
import os
from copy import deepcopy
from datetime import date
from decimal import Decimal as D
from hashlib import sha256
from types import SimpleNamespace
import xml.etree.ElementTree as ET
import pytest
import pytest_asyncio
from sqlalchemy import select, update, delete, func
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from sqlalchemy.exc import DBAPIError
from test_employee_foundation import employee_engine
from test_payroll_tax_policy_corrections_postgresql import tax_engine, _install_guard_migration
from test_payroll_psp_claims_postgresql import psp_engine,doc,register_claim,approve
from test_payroll_psp_monthly_postgresql import seed_month,assess
from test_payroll_psp_financial_integration_postgresql import _prepare_finances
from app.models.payroll_regulatory_artifact import PayrollRegulatoryArtifact as Artifact
from app.models.payroll_regulatory_report import PayrollRegulatoryReport,PayrollRegulatoryReportRow
from app.models.employment_contract import EmploymentContract
from app.models.payroll_statutory import PayrollStatutoryResult
from app.schemas.payroll_regulatory_artifact import RegulatoryArtifactCreate
from app.services.payroll_regulatory_artifact_service import persist_regulatory_xml_artifact,read_regulatory_artifact
from app.services.payroll_regulatory_artifact_source import RegulatoryArtifactError,RegulatoryArtifactNotFound
from app.services.payroll_regulatory_report_service import create_payroll_regulatory_report,generate_payroll_regulatory_report,PayrollRegulatoryReportError
from app.services.payroll_taxpayer_identity_review_service import create_identity_review,decide_identity_review
from app.services.payroll_disbursement_service import (reverse_payroll_disbursement_journal,create_payroll_disbursement,generate_and_post_payroll_disbursement_journal)

pytestmark=[pytest.mark.asyncio,pytest.mark.skipif(os.getenv('RUN_POSTGRES_E2E')!='1',reason='Disposable PostgreSQL required')]


@pytest_asyncio.fixture
async def artifact_engine(psp_engine):
    await _install_guard_migration(psp_engine,'p13regxml261208_internal_xml_artifacts.py')
    yield psp_engine


async def setup(db, *, paid=True, combined=False, peer_hire=False):
    case=await seed_month(db,peers=True,claim=not combined,peer_hire=peer_hire)
    case.company.edrpou='98765432'
    case.company.name='SYNTHETIC <Company> & «Native XML»'
    case.employee.tax_number='0012345678'
    case.employee.payment_iban='UA213223130000026007233566001'
    if combined:
        application=await doc(db,case)
        first=await doc(db,case,kind='birth_or_parentage_or_foreign_age',subject='child-a')
        second=await doc(db,case,kind='birth_or_parentage_or_foreign_age',subject='child-b')
        medical=await doc(db,case,kind='child_under16_moh_conclusion',subject='child-b')
        claim_request=await register_claim(db,case,application,threshold=True,
            grounds=[dict(category='children_two_plus'),dict(category='disabled_child')],
            children=[dict(key='child-a',born_on='2016-01-03',relationship='parent',was_maintained_in_eligible_period=True,
                disabled_during_eligible_period=False,document_ids=[first.id]),
                dict(key='child-b',born_on='2018-01-03',relationship='parent',was_maintained_in_eligible_period=True,
                disabled_during_eligible_period=True,document_ids=[second.id,medical.id])])
        await approve(db,case,claim_request)
    if paid:
        await _prepare_finances(db,case)
    else:
        for calculation in case.calculations:await assess(db,case,calculation)
    identity=await create_identity_review(db,company_id=case.company.id,employee_id=case.employee.id,
        tax_number=case.employee.tax_number,evidence_reference='SYNTHETIC native independent identity',
        valid_from=date(2026,1,1),valid_to=None,created_by=case.creator.id)
    await decide_identity_review(db,company_id=case.company.id,review_id=identity.id,reviewed_by=case.reviewer.id,approved=True)
    case.identity=identity
    case.report=await report(db,case)
    case.data=request(case)
    await db.commit()
    return case


async def report(db,case):
    return await create_payroll_regulatory_report(db,company_id=case.company.id,payroll_period_id=case.period.id,
        report_kind='4df',created_by=case.creator.id)


def request(case, *, key='SYNTHETIC-artifact-original',previous=None,document_type='original'):
    return RegulatoryArtifactCreate(request_key=key,document_type=document_type,previous_artifact_id=previous,
        header=dict(filing_date='2026-10-19',report_number=1,territorial_code='UA80000000000093317',
            director_identity='0012345678',director_name='SYNTHETIC supplied signatory',source_reference='SYNTHETIC header declaration'),
        tax_office_code='2601',identity_review_ids={case.employee.id:case.identity.id})


async def persist(db,case, *, data=None,report_id=None):
    return await persist_regulatory_xml_artifact(db,company_id=case.company.id,
        report_id=report_id or case.report.id,data=data or case.data,actor_id=case.creator.id)


@pytest.mark.parametrize('paid,combined',[(False,False),(True,False),(True,True)])
async def test_real_full_month_artifact_retains_exact_bytes_sources_and_retries(artifact_engine,paid,combined):
    async with AsyncSession(artifact_engine,expire_on_commit=False) as db:
        case=await setup(db,paid=paid,combined=combined)
        old=[(row.id,row.gross_amount,row.net_amount) for row in (await db.scalars(select(PayrollStatutoryResult)
            .where(PayrollStatutoryResult.company_id==case.company.id).order_by(PayrollStatutoryResult.id))).all()]
        out=await persist(db,case);await db.commit()
        retained=await read_regulatory_artifact(db,company_id=case.company.id,artifact_id=out['id'])
        xml=bytes(retained.xml_bytes);snapshot=deepcopy(retained.source_snapshot)
        assert out['created'] and out['official_generation']=='BLOCKED' and not out['statutory_mapping_approved']
        assert out['row_count']==(2 if combined else 1)
        assert retained.xml_sha256==sha256(xml).hexdigest()
        root=ET.fromstring(xml)
        assert root.findtext('DECLARBODY/R01G03A')=='4000.00'
        assert root.findtext('DECLARBODY/R01G03')==('4000.00' if paid else '0.00')
        assert root.findtext('DECLARBODY/R01G04A')==('0.00' if combined else '420.48')
        assert root.findtext('DECLARBODY/R01G04')=='0.00'
        assert snapshot['calculation_ids']==[row.id for row in case.calculations]
        assert len(snapshot['identity_reviews'])==1 and snapshot['identity_reviews'][0]['reviewed_by']==case.reviewer.id
        assert snapshot['header_provenance']['director_identity']['status']=='OPERATOR_DECLARATION_PENDING_AUTHORITY'
        assert 'NONPAYROLL_COMPANY_ACTIVITY_SCOPE_REVIEW' in out['unresolved_dependencies']
        assert retained.manifest['render']['unprojected_sections']['section_ii']['field_count']==46
        assert await db.scalar(select(PayrollRegulatoryReportRow.id).where(PayrollRegulatoryReportRow.company_id==case.company.id)) is None
        assert (await db.get(PayrollRegulatoryReport,case.report.id,populate_existing=True)).status=='draft'
        replay=await persist(db,case)
        assert replay['id']==out['id'] and not replay['created']
        assert old==[(row.id,row.gross_amount,row.net_amount) for row in (await db.scalars(select(PayrollStatutoryResult)
            .where(PayrollStatutoryResult.company_id==case.company.id).order_by(PayrollStatutoryResult.id))).all()]
        with pytest.raises(PayrollRegulatoryReportError):
            await generate_payroll_regulatory_report(db,company_id=case.company.id,
                payroll_regulatory_report_id=case.report.id,generated_by=case.creator.id)
        assert (await db.get(Artifact,out['id'])).xml_bytes==xml
        with pytest.raises(RegulatoryArtifactNotFound):
            await read_regulatory_artifact(db,company_id=case.company.id+999999,artifact_id=out['id'])
        for stmt in (update(Artifact).where(Artifact.id==out['id']).values(xml_bytes=b'<tampered/>'),
                delete(Artifact).where(Artifact.id==out['id'])):
            with pytest.raises(DBAPIError):
                async with db.begin_nested():await db.execute(stmt)
        await db.commit()
        assert (await read_regulatory_artifact(db,company_id=case.company.id,artifact_id=out['id'])).source_snapshot==snapshot


async def test_payment_reversal_creates_append_only_exact_old_new_correction_and_historical_retry(artifact_engine):
    async with AsyncSession(artifact_engine,expire_on_commit=False) as db:
        case=await setup(db)
        first=await persist(db,case);await db.commit()
        saved=await read_regulatory_artifact(db,company_id=case.company.id,artifact_id=first['id'])
        original_xml=bytes(saved.xml_bytes);original_source=deepcopy(saved.source_snapshot)
        for payment in case.payments:
            await reverse_payroll_disbursement_journal(db,company_id=case.company.id,payroll_disbursement_id=payment.id,
                reversal_date=date(2026,9,30),reversed_by=case.creator.id)
        await db.commit()
        # Retry intentionally returns the historical source, despite changed live payments.
        assert (await persist(db,case))['id']==first['id']
        second_report=await report(db,case)
        change=request(case,key='SYNTHETIC-payment-reversal',previous=first['id'],document_type='correction')
        second=await persist(db,case,data=change,report_id=second_report.id);await db.commit()
        new=await read_regulatory_artifact(db,company_id=case.company.id,artifact_id=second['id'])
        assert new.version==2 and new.previous_sha256==saved.artifact_sha256
        assert new.source_snapshot['original_packet']['source_totals']['gross_paid']=='0.00'
        assert new.manifest['emitted_packet']['source_totals']['gross_paid']=='-4000.00'
        assert [row['values']['correction_marker'] for row in new.manifest['emitted_packet']['rows']]==[1,0]
        assert new.manifest['emitted_packet']['rows'][0]['values']['gross_paid']=='4000.00'
        assert new.manifest['emitted_packet']['rows'][1]['values']['gross_paid']=='0.00'
        assert new.manifest['render']['physical_row_totals']['gross_accrued']=='8000.00'
        assert (await read_regulatory_artifact(db,company_id=case.company.id,artifact_id=first['id'])).xml_bytes==original_xml
        assert saved.source_snapshot==original_source
        third_report=await report(db,case)
        with pytest.raises(RegulatoryArtifactError,match='latest'):
            await persist(db,case,data=request(case,key='SYNTHETIC-stale-chain',previous=first['id'],document_type='correction'),report_id=third_report.id)
        # No changed rows may be silently called a new correction.
        with pytest.raises(RegulatoryArtifactError,match='no changed'):
            await persist(db,case,data=request(case,key='SYNTHETIC-unchanged',previous=second['id'],document_type='correction'),report_id=third_report.id)
        assert await db.scalar(select(func.count()).select_from(Artifact).where(Artifact.company_id==case.company.id))==2
        # A third revision uses version 2's complete zero-paid state, not its
        # emitted -4000 correction delta, as the exact previous row values.
        for calculation,taxes in zip(case.calculations,case.taxes):
            payment=await create_payroll_disbursement(db,company_id=case.company.id,
                payroll_calculation_id=calculation.id,bank_account_id=case.bank.id,
                amount=taxes.net_amount,payment_date=date(2026,9,30),created_by=case.creator.id,
                request_key='SYNTHETIC-artifact-repayment-'+str(calculation.id))
            await generate_and_post_payroll_disbursement_journal(db,company_id=case.company.id,
                payroll_disbursement_id=payment.id,created_by=case.creator.id)
        await db.commit()
        third=await persist(db,case,data=request(case,key='SYNTHETIC-third-revision',previous=second['id'],
            document_type='correction'),report_id=third_report.id)
        await db.commit()
        final=await read_regulatory_artifact(db,company_id=case.company.id,artifact_id=third['id'])
        assert final.version==3 and final.previous_artifact_id==second['id']
        assert final.manifest['emitted_packet']['source_totals']['gross_paid']=='4000.00'
        assert final.manifest['emitted_packet']['rows'][0]['values']['gross_paid']=='0.00'
        assert final.manifest['emitted_packet']['rows'][1]['values']['gross_paid']=='4000.00'
        assert final.source_snapshot['original_packet']['source_totals']['gross_paid']=='4000.00'
        assert (await read_regulatory_artifact(db,company_id=case.company.id,artifact_id=first['id'])).xml_bytes==original_xml


@pytest.mark.parametrize('failure',['identity_omitted','identity_foreign','missing_contract','wrong_report_kind','wrong_company','different_request'])
async def test_full_company_membership_and_atomic_failure(artifact_engine,failure):
    async with AsyncSession(artifact_engine,expire_on_commit=False) as db:
        case=await setup(db,paid=False)
        data=case.data
        if failure=='identity_omitted':
            data=data.model_copy(update={'identity_review_ids':{case.employee.id+100:case.identity.id}})
        elif failure=='identity_foreign':
            data=data.model_copy(update={'identity_review_ids':{case.employee.id:case.identity.id+99999}})
        elif failure=='missing_contract':
            db.add(EmploymentContract(company_id=case.company.id,employee_id=case.employee.id,contract_number='SYNTHETIC-MISSING',
                contract_type='standard',employment_kind='internal_secondary',work_arrangement='part_time',
                start_date=date(2026,1,1),status='active',created_by=case.creator.id));await db.flush()
        elif failure=='wrong_report_kind':
            case.report=await create_payroll_regulatory_report(db,company_id=case.company.id,
                payroll_period_id=case.period.id,report_kind='d1',created_by=case.creator.id)
        elif failure=='wrong_company':
            with pytest.raises(RegulatoryArtifactError):
                await persist_regulatory_xml_artifact(db,company_id=case.company.id+99999,
                    report_id=case.report.id,data=data,actor_id=case.creator.id)
            return
        elif failure=='different_request':
            out=await persist(db,case);await db.commit()
            data=data.model_copy(update={'document_number':2})
            with pytest.raises(RegulatoryArtifactError,match='Idempotency'):
                await persist(db,case,data=data)
            assert await db.scalar(select(func.count()).select_from(Artifact).where(Artifact.company_id==case.company.id))==1
            return
        with pytest.raises((RegulatoryArtifactError,ValueError)):
            await persist(db,case,data=data)
        assert await db.scalar(select(Artifact.id).where(Artifact.company_id==case.company.id)) is None
        assert (await db.get(PayrollRegulatoryReport,case.report.id)).status=='draft'
        await db.rollback()


async def test_parallel_retries_produce_one_retained_artifact(artifact_engine):
    async with AsyncSession(artifact_engine,expire_on_commit=False) as db:
        case=await setup(db,paid=False)
    sessions=async_sessionmaker(artifact_engine,expire_on_commit=False)
    async def writer():
        async with sessions() as db:
            result=await persist(db,case);await db.commit();return result
    values=await asyncio.wait_for(asyncio.gather(writer(),writer(),writer()),30)
    assert len({value['id'] for value in values})==1 and sum(value['created'] for value in values)==1
    async with sessions() as db:
        assert await db.scalar(select(func.count()).select_from(Artifact).where(Artifact.company_id==case.company.id))==1


async def test_db_rejects_rehashed_xml_that_disagrees_with_real_native_rows(artifact_engine,monkeypatch):
    from app.services import payroll_regulatory_artifact_service as service
    real=service.build_native_4df_preview
    def corrupt(*args,**kwargs):
        rendered=real(*args,**kwargs)
        xml=rendered['xml'].replace(b'>4000.00<',b'>4001.00<',1)
        assert xml!=rendered['xml']
        return dict(rendered,xml=xml,document_sha256=sha256(xml).hexdigest())
    async with AsyncSession(artifact_engine,expire_on_commit=False) as db:
        case=await setup(db,paid=False)
        monkeypatch.setattr(service,'build_native_4df_preview',corrupt)
        with pytest.raises(DBAPIError,match='XML physical row'):
            async with db.begin_nested():await persist(db,case)
        assert await db.scalar(select(Artifact.id).where(Artifact.company_id==case.company.id)) is None
        await db.rollback()

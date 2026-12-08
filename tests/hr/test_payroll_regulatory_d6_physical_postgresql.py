"""Join existing reviewed D6 evidence + live HR + physical quantity projection."""
import os
from copy import deepcopy
from decimal import Decimal as D
import pytest
from sqlalchemy.ext.asyncio import AsyncSession
from test_employee_foundation import employee_engine
from test_payroll_regulatory_readiness_postgresql import seed
from test_payroll_d6_evidence_postgresql import request,reviewer_id,approve
from app.services.payroll_d6_evidence_service import create_evidence
from app.services.payroll_regulatory_d5_d6_workflow import project_reviewed_d6_physical_candidates,D5D6WorkflowError

pytestmark=[pytest.mark.asyncio,pytest.mark.skipif(os.getenv('RUN_POSTGRES_E2E')!='1',reason='Disposable PostgreSQL required')]


@pytest.mark.parametrize('unit',['days','hours'])
async def test_real_reviewed_interval_is_bound_without_approving_code_or_unknown_fields(employee_engine,unit):
    async with AsyncSession(employee_engine,expire_on_commit=False) as db:
        company,user,contract,calc,*_=await seed(db)
        reviewer=await reviewer_id(db,company,user)
        data=request(contract,calc,'physical-original')
        data.intervals[0].basis_code_candidate='ЗПЗ013А1'
        data.intervals[0].unit=unit
        if unit=='hours':
            data.intervals[0].quantity=D('15.5');data.intervals[0].normal_quantity=D('160.25')
        item=await create_evidence(db,company_id=company.id,actor_id=user.id,data=data)
        with pytest.raises(D5D6WorkflowError,match='Complete independently reviewed'):
            await project_reviewed_d6_physical_candidates(db,company_id=company.id,payroll_period_id=calc.payroll_period_id)
        await approve(db,company,reviewer,item);await db.commit()
        original=deepcopy(item.payload)
        output=await project_reviewed_d6_physical_candidates(db,company_id=company.id,payroll_period_id=calc.payroll_period_id)
        row=output['rows'][0]
        assert row['values']['special_service_code']=='ЗПЗ013А1'
        assert row['source_proof']['live_hr_binding_sha256']
        assert row['source_proof']['review_id'] and row['evidence_id']==item.id
        assert 'citizenship' in row['missing_required_fields']
        assert 'attestation_order_date' not in row['values'] and 'seasonal' not in row['values']
        assert row['values']['service_days']==15 if unit=='days' else row['values']['service_minutes']==30
        assert output['statutory_mapping_approved'] is False and output['official_rows_generated']==0
        assert item.payload==original and not db.new and not db.dirty
        assert output==await project_reviewed_d6_physical_candidates(db,company_id=company.id,payroll_period_id=calc.payroll_period_id)
        change=await create_evidence(db,company_id=company.id,actor_id=user.id,
            data=request(contract,calc,'physical-no-application',item.id,False))
        await approve(db,company,reviewer,change);await db.commit()
        current=await project_reviewed_d6_physical_candidates(db,company_id=company.id,payroll_period_id=calc.payroll_period_id)
        assert current['rows']==[] and current['status']=='REVIEWED_NOT_APPLICABLE'
        assert current['source_evidence_count']==1 and item.payload==original


async def test_approved_fraction_of_minute_is_not_rounded_into_filing_quantity(employee_engine):
    async with AsyncSession(employee_engine,expire_on_commit=False) as db:
        company,user,contract,calc,*_=await seed(db)
        data=request(contract,calc,'physical-not-representable')
        data.intervals[0].basis_code_candidate='ЗПЗ013А1'
        data.intervals[0].unit='hours';data.intervals[0].quantity=D('1.001')
        item=await create_evidence(db,company_id=company.id,actor_id=user.id,data=data)
        await approve(db,company,await reviewer_id(db,company,user),item);await db.commit()
        with pytest.raises(D5D6WorkflowError,match='rounded'):
            await project_reviewed_d6_physical_candidates(db,company_id=company.id,payroll_period_id=calc.payroll_period_id)
        assert not db.new and not db.dirty

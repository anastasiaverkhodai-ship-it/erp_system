"""Independent database rejection of resealed forged minimum-wage requests.

All documents, identities and financial facts are SYNTHETIC. These tests use
actual deployed guards, including commit-time checks, in a disposable database.
"""
from copy import deepcopy
from decimal import Decimal
import os
import pytest
from sqlalchemy import func, select
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession
from test_employee_foundation import employee_engine
from test_payroll_tax_policy_corrections_postgresql import tax_engine
from test_payroll_psp_claims_postgresql import psp_engine
from test_payroll_minimum_wage_month_corrections_postgresql import (
    minimum_month_engine, _seed, _data, _apply, Request, Review, Application,
)
from app.services.payroll_minimum_wage_correction_service import (
    request_minimum_wage_month_correction, apply_minimum_wage_month_correction,
    MinimumWageMonthCorrectionError,
)
from app.services.payroll_tax_policy_correction_source import source_hash, TaxPolicyCorrectionError

pytestmark = [pytest.mark.asyncio, pytest.mark.skipif(
    os.getenv('RUN_POSTGRES_E2E') != '1', reason='Disposable PostgreSQL required')]

@pytest.mark.parametrize('forgery', ['missing_peer', 'planned_gross', 'original_net', 'missing_psp'])
async def test_resealed_forgery_is_rejected_by_native_database_proof(minimum_month_engine, forgery):
    async with AsyncSession(minimum_month_engine, expire_on_commit=False) as db:
        case = await _seed(db, posted=True)
        original = await request_minimum_wage_month_correction(db, company_id=case.company.id,
            data=_data(case, 3840), actor_id=case.creator.id)
        await db.commit()
        payload, source = deepcopy(original.payload), deepcopy(original.source_snapshot)
        payload['request_key'] = 'SYNTHETIC-FORGED-' + forgery
        if forgery == 'missing_peer':
            source['calculation_ids'] = source['calculation_ids'][:1]
            source['calculations'] = source['calculations'][:1]
            source['replacement_plan'] = source['replacement_plan'][:1]
        elif forgery == 'planned_gross':
            row = source['replacement_plan'][0]
            row['gross_amount'] = str(Decimal(row['gross_amount']) + Decimal('.01'))
        elif forgery == 'original_net':
            row = source['calculations'][0]['financial']
            row['net'] = str(Decimal(row['net']) + Decimal('.01'))
        else:
            source['calculations'][0]['psp_binding'] = None
            source['calculations'][0]['psp_decision'] = None
        with pytest.raises(DBAPIError) as caught:
            async with db.begin_nested():
                db.add(Request(company_id=original.company_id, employee_id=original.employee_id,
                    payroll_period_id=original.payroll_period_id, calculation_id=original.calculation_id,
                    request_key=payload['request_key'], fingerprint=source_hash(payload), payload=payload,
                    source_snapshot=source, source_sha256=source_hash(source), created_by=case.creator.id))
                await db.flush()
        assert getattr(caught.value.orig, 'sqlstate', None) == '23514'
        assert await db.scalar(select(func.count()).select_from(Request).where(Request.company_id==case.company.id)) == 1
        assert await db.scalar(select(func.count()).select_from(Review).where(Review.company_id==case.company.id)) == 0
        assert await db.scalar(select(func.count()).select_from(Application).where(Application.company_id==case.company.id)) == 0
        await db.commit()

async def test_author_cannot_review_and_stale_pending_request_cannot_replace_newer_payroll(minimum_month_engine):
    async with AsyncSession(minimum_month_engine, expire_on_commit=False) as db:
        case = await _seed(db, posted=True)
        first = await request_minimum_wage_month_correction(db, company_id=case.company.id,
            data=_data(case,3840), actor_id=case.creator.id)
        pending = await request_minimum_wage_month_correction(db, company_id=case.company.id,
            data=_data(case,2880,key='SYNTHETIC-OLDER-PENDING'), actor_id=case.creator.id)
        await db.commit()
        with pytest.raises(MinimumWageMonthCorrectionError, match='Independent reviewer'):
            await apply_minimum_wage_month_correction(db, company_id=case.company.id,
                request_id=first.id, actor_id=case.creator.id)
        result = await _apply(db,case,first)
        await db.commit()
        with pytest.raises(TaxPolicyCorrectionError, match='Current payroll calculation not found'):
            await _apply(db,case,pending)
        assert await db.scalar(select(func.count()).select_from(Review).where(Review.company_id==case.company.id)) == 1
        assert await db.scalar(select(func.count()).select_from(Application).where(Application.company_id==case.company.id)) == 1
        assert (await _apply(db,case,first)).id == result.id

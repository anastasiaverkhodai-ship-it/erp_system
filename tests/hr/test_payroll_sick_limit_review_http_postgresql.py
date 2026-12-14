"""Access-controlled explanation of a refused calculation, never a manual amount override."""
from datetime import date
from decimal import Decimal as D
import os
from types import SimpleNamespace

from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
import pytest
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import get_current_user
from app.api.v1.payroll_leave_pay import router
from app.core.database import get_db
from app.models.payroll_sick_leave import PayrollSickLeaveCalculation as Sick
from app.models.permission import Permission
from app.models.rbac import role_permissions
from app.models.role import Role
from app.models.user_company_role import UserCompanyRole
from test_employee_foundation import employee_engine
from test_payroll_sick_first_day import setup_first_day
from test_payroll_sick_limit_review_postgresql import _mixed_external


pytestmark = [pytest.mark.asyncio, pytest.mark.skipif(
    os.getenv('RUN_POSTGRES_E2E') != '1', reason='Disposable PostgreSQL required')]


@pytest.mark.parametrize('case', ['FIRST_DAY_JANUARY_REFERENCE', 'MIXED_DAILY_OR_MONTHLY_LIMIT'])
async def test_sick_limit_question_is_private_reproducible_and_cannot_override(case, employee_engine):
    async with AsyncSession(employee_engine, expire_on_commit=False) as db:
        if case == 'FIRST_DAY_JANUARY_REFERENCE':
            co, user, _, _, leave, proof = await setup_first_day(
                db, salary=D('180000'), hire=date(2026, 1, 1))
            cid, uid, proof_id = co.id, user.id, proof.id
        else:
            leave, args = await _mixed_external(db, months=120)
            cid, uid, proof_id = args['company_id'], args['calculated_by'], args['insurance_evidence_id']
        path = f'/companies/{cid}/leave-requests/{leave.id}/sick-calculation/from-history'
        role = Role(name='SYNTHETIC sick limits')
        permission = Permission(name='employees.manage')
        db.add_all([role, permission])
        await db.flush()
        await db.execute(role_permissions.insert(), [dict(role_id=role.id, permission_id=permission.id)])
        db.add(UserCompanyRole(user_id=uid, company_id=cid, role_id=role.id))
        await db.commit()
        api = FastAPI()
        api.include_router(router)

        async def session():
            yield db

        api.dependency_overrides[get_db] = session
        api.dependency_overrides[get_current_user] = lambda: SimpleNamespace(id=uid)
        body = dict(insurance_evidence_id=proof_id)
        async with AsyncClient(transport=ASGITransport(app=api), base_url='http://test') as client:
            for override in ('_verified_benefit', 'payment_bound', 'monthly_maximum'):
                response = await client.post(path, json={**body, override: 1})
                assert response.status_code == 422
            response = await client.post(path, json=body)
            assert response.status_code == 409
            assert response.headers['cache-control'] == 'no-store'
            review = response.json()['detail']
            assert review['code'] == case and review['status'] == 'BLOCKED'
            assert review['basis'] and review['next_step'] and review['question']
            assert '1234567890' not in response.text and 'SYNTHETIC' not in response.text
            if case == 'FIRST_DAY_JANUARY_REFERENCE':
                assert [v['reference_month'] for v in review['alternatives']] == ['2025-12', '2026-01']
            else:
                assert not review['gross_daily_limit_exceeded']
                assert review['payment_upper_31_days'] == '173600.00'
            assert (await client.post(path, json=body)).json() == response.json()
            assert await db.scalar(select(func.count()).select_from(Sick)) == 0

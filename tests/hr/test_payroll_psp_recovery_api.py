"""Company RBAC must authorize the actual posting/reversal, not only creation."""
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch
import importlib
import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from app.api.deps import get_current_user
from app.core.database import get_db
from app.api.v1 import payroll_psp_recovery as api
from app.models.payroll_psp_recovery import PayrollPSPRecoveryReview, PayrollPSPRecoveryEvent

ROUTES = [
    ('review', 'review_recovery_case', 'journal_entries.approve',
     {'review_reference': 'SYNTHETIC independent document review'}),
    ('collections', 'collect_recovery_from_salary', 'journal_entries.approve',
     {'income_calculation_id': 3, 'collection_date': '2026-09-30',
      'principal': '100', 'penalty': '0', 'authority_evidence_id': 4,
      'bank_account_id': 5, 'request_key': 'SYNTHETIC-COLLECTION'}),
    ('external-events', 'record_external_recovery_event', 'journal_entries.approve',
     {'evidence_id': 4, 'request_key': 'SYNTHETIC-EXTERNAL'}),
    ('reversals', 'reverse_recovery_event', 'journal_entries.reverse',
     {'evidence_id': 4, 'request_key': 'SYNTHETIC-REVERSAL'}),
]


def setup(granted):
    app = FastAPI()
    app.include_router(api.router)
    db = AsyncMock()
    checked = []
    async def execute(query):
        params = query.compile().params
        assert 42 in params.values() and 7 in params.values()
        permission = next(value for value in params.values() if isinstance(value, str))
        checked.append(permission)
        return SimpleNamespace(scalar_one_or_none=lambda: 1 if permission in granted else None)
    db.execute.side_effect = execute
    app.dependency_overrides[get_current_user] = lambda: SimpleNamespace(id=7)
    async def session():
        yield db
    app.dependency_overrides[get_db] = session
    return app, db, checked


@pytest.mark.asyncio
@pytest.mark.parametrize('route,service,critical,payload', ROUTES)
@pytest.mark.parametrize('missing', [None, 'employees.manage', 'journal_entries.create', 'critical'])
async def test_posting_or_reversal_requires_each_real_company_permission(route, service, critical, payload, missing):
    required = {'employees.manage', 'journal_entries.create', critical}
    missing = critical if missing == 'critical' else missing
    app, db, checked = setup(required - {missing})
    module = importlib.import_module('app.services.payroll_psp_recovery_reversal') if route == 'reversals' else api
    row = PayrollPSPRecoveryReview(id=9) if route == 'review' else PayrollPSPRecoveryEvent(id=9)
    with patch.object(module, service, AsyncMock(return_value=row)) as operation:
        async with AsyncClient(transport=ASGITransport(app=app), base_url='http://test') as client:
            response = await client.post('/companies/42/payroll-psp-recovery/cases/8/' + route, json=payload)
    assert response.status_code == (201 if missing is None else 403), response.text
    if missing is None:
        assert set(checked) == required
        assert operation.await_args.kwargs['company_id'] == 42
        assert operation.await_args.kwargs['case_id'] == 8
        assert operation.await_args.kwargs['actor_id'] == 7
        db.commit.assert_awaited_once()
    else:
        operation.assert_not_awaited()
        db.commit.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize('where', ['service', 'commit'])
async def test_recovery_failure_rolls_back_without_accepting_partial_posting(where):
    app, db, _ = setup({'employees.manage', 'journal_entries.create', 'journal_entries.approve'})
    if where == 'commit':
        db.commit.side_effect = RuntimeError('SYNTHETIC deferred financial proof rejected')
    with patch.object(api, 'review_recovery_case', AsyncMock(
            side_effect=ValueError('SYNTHETIC invalid source') if where == 'service' else None,
            return_value=PayrollPSPRecoveryReview(id=9))):
        async with AsyncClient(transport=ASGITransport(app=app, raise_app_exceptions=False), base_url='http://test') as client:
            response = await client.post('/companies/42/payroll-psp-recovery/cases/8/review',
                json={'review_reference': 'SYNTHETIC independent document review'})
    assert response.status_code == (409 if where == 'service' else 500)
    db.rollback.assert_awaited_once()

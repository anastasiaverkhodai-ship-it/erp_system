"""Pure ASGI endpoint checks: no database connection or financial gate implied."""
from datetime import date
from types import SimpleNamespace as Row
from unittest.mock import AsyncMock, Mock
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy.exc import DBAPIError

from app.api.deps import get_current_user
from app.core.database import get_db
from app.services.payroll_tax_policy_correction_source import TaxPolicyCorrectionError
import app.api.v1.payroll_psp_recalculations as api
from test_payroll_psp_recalculation_contract import command

PREFIX = '/companies/23/payroll-psp-recalculations'


def client(*, permissions=True, actor=7):
    app = FastAPI()
    app.include_router(api.router)
    db = AsyncMock()
    async def execute(statement):
        params = statement.compile().params
        permitted = permissions if isinstance(permissions, bool) else params['name_1'] in permissions
        return Mock(scalar_one_or_none=lambda: 1 if permitted else None)
    db.execute.side_effect = execute
    app.dependency_overrides[get_current_user] = lambda: Row(id=actor)
    app.dependency_overrides[get_db] = lambda: db
    return TestClient(app), db


@pytest.mark.parametrize('path', ['/requests', '/requests/44/apply'])
def test_both_routes_require_authentication(path):
    app = FastAPI()
    app.include_router(api.router)
    assert TestClient(app).post(PREFIX + path, json=command().model_dump(mode='json')).status_code == 401


@pytest.mark.parametrize('path', ['/requests', '/requests/44/apply'])
def test_company_permission_cannot_be_borrowed(path):
    session, db = client(permissions=False)
    assert session.post(PREFIX + path, json=command().model_dump(mode='json')).status_code == 403
    db.commit.assert_not_awaited()
    for call in db.execute.await_args_list:
        assert 23 in call.args[0].compile().params.values()


def test_apply_also_requires_accounting_permission(monkeypatch):
    fn = AsyncMock()
    monkeypatch.setattr(api, 'apply_psp_recalculation', fn)
    session, db = client(permissions={'employees.manage'})
    assert session.post(PREFIX + '/requests/44/apply').status_code == 403
    fn.assert_not_awaited()
    db.commit.assert_not_awaited()


def test_request_derives_actor_company_and_returns_complete_batch(monkeypatch):
    fn = AsyncMock(return_value=[Row(id=44), Row(id=45)])
    monkeypatch.setattr(api, 'request_psp_recalculation', fn)
    monkeypatch.setattr(api, 'request_response', AsyncMock(side_effect=lambda db, row: dict(id=row.id)))
    session, db = client()
    response = session.post(PREFIX + '/requests', json=command().model_dump(mode='json'))
    assert response.status_code == 201
    assert response.json() == dict(anchor_request_id=44, requests=[dict(id=44), dict(id=45)])
    assert fn.await_args.args == (db,)
    assert fn.await_args.kwargs == dict(company_id=23, data=command(), actor_id=7)
    db.commit.assert_awaited_once()
    db.rollback.assert_not_awaited()


@pytest.mark.parametrize('extra', [dict(actor_id=999), dict(company_id=999),
    dict(recalculation_basis={'members': []}), dict(changes={'profiles': [], 'rules': []})])
def test_public_command_cannot_supply_trusted_source_or_actor(extra, monkeypatch):
    fn = AsyncMock()
    monkeypatch.setattr(api, 'request_psp_recalculation', fn)
    session, db = client()
    assert session.post(PREFIX + '/requests', json=command().model_dump(mode='json') | extra).status_code == 422
    fn.assert_not_awaited()
    db.commit.assert_not_awaited()


def test_apply_calls_whole_batch_once_using_route_anchor(monkeypatch):
    rows = [Row(id=81, correction_date=date(2026, 9, 30)), Row(id=82, correction_date=date(2026, 9, 30))]
    fn = AsyncMock(return_value=rows)
    monkeypatch.setattr(api, 'apply_psp_recalculation', fn)
    rendered = AsyncMock(side_effect=lambda db, row, **kw: dict(id=row.id))
    monkeypatch.setattr(api, 'application_response', rendered)
    session, db = client()
    response = session.post(PREFIX + '/requests/45/apply')
    assert response.status_code == 201 and response.json() == dict(applications=[dict(id=81), dict(id=82)])
    fn.assert_awaited_once_with(db, company_id=23, anchor_request_id=45, actor_id=7)
    assert [call.kwargs['as_of'] for call in rendered.await_args_list] == [date(2026, 9, 30)] * 2
    db.commit.assert_awaited_once()
    db.rollback.assert_not_awaited()


@pytest.mark.parametrize('operation', ['request', 'apply'])
def test_service_rejection_rolls_back_whole_batch(operation, monkeypatch):
    monkeypatch.setattr(api, operation + '_psp_recalculation', AsyncMock(
        side_effect=TaxPolicyCorrectionError('Independent reviewer required')))
    session, db = client()
    path = '/requests' if operation == 'request' else '/requests/44/apply'
    response = session.post(PREFIX + path, json=command().model_dump(mode='json'))
    assert response.status_code == 409 and response.json()['detail'] == 'Independent reviewer required'
    db.commit.assert_not_awaited()
    db.rollback.assert_awaited_once()


def test_deferred_database_failure_is_rolled_back_without_exposing_document_data(monkeypatch):
    monkeypatch.setattr(api, 'apply_psp_recalculation', AsyncMock(return_value=[]))
    session, db = client()
    db.commit.side_effect = DBAPIError('SYNTHETIC secret statement', {'document': 'SYNTHETIC bytes'}, ValueError('SYNTHETIC secret'), False)
    response = session.post(PREFIX + '/requests/44/apply')
    assert response.status_code == 409
    assert response.json() == dict(detail='PSP_RECALCULATION_HISTORY_CONSTRAINT')
    db.rollback.assert_awaited_once()

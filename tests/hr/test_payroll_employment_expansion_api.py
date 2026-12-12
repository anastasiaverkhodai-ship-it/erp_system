from types import SimpleNamespace as Row
from unittest.mock import AsyncMock,Mock
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy.exc import DBAPIError
from app.api.deps import get_current_user
from app.core.database import get_db
import app.api.v1.payroll_employment_expansions as api

PATH='/companies/3/payroll-employment-expansions'
BODY=dict(calculation_id=4,request_key='SYNTHETIC-EXPANSION',correction_date='2026-10-29',reason='SYNTHETIC verified new employment',fresh_contract_norms=[dict(employment_contract_id=5,full_time_norm_minutes=10560,norm_reference='SYNTHETIC verified calendar')])

def client(permissions=True):
    app=FastAPI();app.include_router(api.router);db=AsyncMock()
    async def execute(statement):
        allowed=permissions if isinstance(permissions,bool) else statement.compile().params['name_1'] in permissions
        return Mock(scalar_one_or_none=lambda:1 if allowed else None)
    db.execute.side_effect=execute
    app.dependency_overrides[get_current_user]=lambda:Row(id=7)
    app.dependency_overrides[get_db]=lambda:db
    return TestClient(app),db

@pytest.mark.parametrize('method,path',[('post','/requests'),('post','/requests/1/apply'),('get','/requests/1')])
def test_routes_require_authentication(method,path):
    app=FastAPI();app.include_router(api.router)
    assert getattr(TestClient(app),method)(PATH+path).status_code==401

def test_review_requires_accounting_permission(monkeypatch):
    fn=AsyncMock();monkeypatch.setattr(api,'apply_employment_expansion',fn)
    session,db=client({'employees.manage'})
    assert session.post(PATH+'/requests/1/apply').status_code==403
    fn.assert_not_awaited();db.commit.assert_not_awaited()

def test_authenticated_company_and_actor_are_server_owned(monkeypatch):
    fn=AsyncMock(return_value=Row(id=1));monkeypatch.setattr(api,'request_employment_expansion',fn)
    monkeypatch.setattr(api,'request_response',AsyncMock(return_value=dict(id=1)))
    session,db=client();response=session.post(PATH+'/requests',json=BODY)
    assert response.status_code==201
    assert fn.await_args.kwargs['company_id']==3 and fn.await_args.kwargs['actor_id']==7
    db.commit.assert_awaited_once()
    assert session.post(PATH+'/requests',json=BODY|dict(actor_id=999)).status_code==422

def test_cross_company_permission_rejected():
    session,db=client(False)
    assert session.post(PATH+'/requests',json=BODY).status_code==403
    db.commit.assert_not_awaited()

def test_direct_database_rejection_rolls_back_without_source_disclosure(monkeypatch):
    error=DBAPIError('SYNTHETIC private query',{},ValueError('SYNTHETIC hidden evidence'),False)
    monkeypatch.setattr(api,'request_employment_expansion',AsyncMock(side_effect=error))
    session,db=client();response=session.post(PATH+'/requests',json=BODY)
    assert response.status_code==409 and response.json()['detail']=='EMPLOYMENT_EXPANSION_HISTORY_CONSTRAINT'
    db.rollback.assert_awaited_once();db.commit.assert_not_awaited()


@pytest.mark.parametrize('extra',[{'company_id':999},{'source_snapshot':{}},{'output_members':{}},{'approved':True}])
def test_caller_cannot_supply_native_snapshot_or_approval(extra):
    session,db=client()
    assert session.post(PATH+'/requests',json=BODY|extra).status_code==422
    db.commit.assert_not_awaited()


def test_duplicate_norm_membership_and_noninteger_norm_are_rejected():
    session,db=client()
    assert session.post(PATH+'/requests',json=BODY|{'fresh_contract_norms':BODY['fresh_contract_norms']*2}).status_code==422
    assert session.post(PATH+'/requests',json=BODY|{'fresh_contract_norms':[BODY['fresh_contract_norms'][0]|{'full_time_norm_minutes':True}]}).status_code==422


def test_review_cannot_post_with_only_draft_journal_permission(monkeypatch):
    fn=AsyncMock();monkeypatch.setattr(api,'apply_employment_expansion',fn)
    session,db=client({'employees.manage','journal_entries.create'})
    assert session.post(PATH+'/requests/1/apply').status_code==403
    fn.assert_not_awaited();db.commit.assert_not_awaited()

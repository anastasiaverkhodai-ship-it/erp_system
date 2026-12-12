from copy import deepcopy
from types import SimpleNamespace as Row
from unittest.mock import AsyncMock,Mock
import base64
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy.exc import DBAPIError
from app.api.deps import get_current_user
from app.core.database import get_db
from test_payroll_personnel_reporting_facts import body
import app.api.v1.payroll_personnel_reporting_facts as api

PATH='/companies/3/employees/4/payroll-reporting-facts'


def client(permissions=True):
    app=FastAPI();app.include_router(api.router);db=AsyncMock()
    async def execute(statement):
        allowed=permissions if isinstance(permissions,bool) else statement.compile().params['name_1'] in permissions
        return Mock(scalar_one_or_none=lambda:1 if allowed else None)
    db.execute.side_effect=execute
    app.dependency_overrides[get_current_user]=lambda:Row(id=7)
    app.dependency_overrides[get_db]=lambda:db
    return TestClient(app),db


@pytest.mark.parametrize('method,suffix',[('post',''),('post','/9/review'),('get','/9'),('get','/9/content')])
def test_private_fact_routes_require_authentication(method,suffix):
    app=FastAPI();app.include_router(api.router)
    assert getattr(TestClient(app),method)(PATH+suffix).status_code==401


def test_create_scopes_employee_company_actor_and_does_not_return_document_bytes(monkeypatch):
    fn=AsyncMock(return_value=Row(id=9));monkeypatch.setattr(api,'create_personnel_reporting_fact',fn)
    monkeypatch.setattr(api,'personnel_fact_response',AsyncMock(return_value=dict(id=9,official_generation='BLOCKED')))
    session,db=client();data=body()
    data['document'].update(source_kind='uploaded_copy',archive_reference=None,content_media_type='text/plain')
    private=b'SYNTHETIC confidential employee document'
    result=session.post(PATH,json=dict(data=data,content_base64=base64.b64encode(private).decode()))
    assert result.status_code==201 and private.decode() not in result.text
    kwargs=fn.await_args.kwargs
    assert (kwargs['company_id'],kwargs['employee_id'],kwargs['actor_id'],kwargs['content_bytes'])==(3,4,7,private)
    db.commit.assert_awaited_once()


@pytest.mark.parametrize('payload',[{'data':body(),'content_base64':'PRIVATE!invalid*base64'},
    {'data':body(value='PRIVATE guessed citizenship')}, {'data':body(),'actor_id':99}])
def test_invalid_private_submission_rolls_back_without_echoing_input(monkeypatch,payload):
    fn=AsyncMock();monkeypatch.setattr(api,'create_personnel_reporting_fact',fn)
    session,db=client();result=session.post(PATH,json=payload)
    assert result.status_code==422 and result.json()=={'detail':'INVALID_PERSONNEL_FACT_SUBMISSION'}
    assert 'PRIVATE' not in result.text
    fn.assert_not_awaited();db.rollback.assert_awaited_once();db.commit.assert_not_awaited()


def test_database_failure_never_discloses_uploaded_bytes_or_statement_parameters(monkeypatch):
    error=DBAPIError('PRIVATE query',{'document_content':b'PRIVATE original'},ValueError('PRIVATE metadata'),False)
    monkeypatch.setattr(api,'create_personnel_reporting_fact',AsyncMock(side_effect=error))
    session,db=client();result=session.post(PATH,json={'data':body()})
    assert result.status_code==409 and result.json()['detail']=='PERSONNEL_FACT_STORAGE_CONSTRAINT'
    assert 'PRIVATE' not in result.text
    db.rollback.assert_awaited_once();db.commit.assert_not_awaited()


@pytest.mark.parametrize('method,suffix,payload',[('post','',{'data':body()}),
    ('post','/9/review',{'decision':'approved','review_reference':'SYNTHETIC independent check'}),('get','/9',None)])
def test_foreign_company_permission_denies_before_any_source_service(method,suffix,payload):
    session,db=client(False)
    result=getattr(session,method)(PATH+suffix,**({'json':payload} if payload else {}))
    assert result.status_code==403;db.commit.assert_not_awaited()


def test_content_endpoint_requires_exact_tenant_employee_and_uses_attachment_headers(monkeypatch):
    fn=AsyncMock(return_value=Row(id=9,document_content=b'PRIVATE bytes',payload={'document':{'content_media_type':'text/plain'}}))
    monkeypatch.setattr(api,'get_personnel_fact',fn)
    session,_=client({'employees.read'});result=session.get(PATH+'/9/content')
    assert result.status_code==200 and result.content==b'PRIVATE bytes'
    assert result.headers['cache-control']=='no-store' and result.headers['x-content-type-options']=='nosniff'
    assert 'attachment' in result.headers['content-disposition']
    assert fn.await_args.kwargs==dict(company_id=3,employee_id=4,fact_id=9)

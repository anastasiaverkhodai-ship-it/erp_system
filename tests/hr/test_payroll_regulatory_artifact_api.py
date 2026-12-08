"""Company permission, exact stored download and rollback/privacy boundaries."""
from types import SimpleNamespace
from unittest.mock import AsyncMock,patch
import pytest
from fastapi import FastAPI
from httpx import ASGITransport,AsyncClient
from app.api.deps import get_current_user
from app.core.database import get_db
from app.api.v1 import payroll_regulatory_artifacts as module
from app.services.payroll_regulatory_artifact_source import RegulatoryArtifactNotFound
from tests.hr.test_payroll_regulatory_artifact import payload


def setup(allowed):
    app=FastAPI();app.include_router(module.router,prefix='/companies/{company_id}')
    db=AsyncMock();db.execute.return_value=SimpleNamespace(scalar_one_or_none=lambda:1 if allowed else None)
    app.dependency_overrides[get_current_user]=lambda:SimpleNamespace(id=7)
    async def session():yield db
    app.dependency_overrides[get_db]=session
    return app,db


@pytest.mark.asyncio
@pytest.mark.parametrize('allowed',[False,True])
async def test_creation_requires_tenant_permission_and_passes_server_actor(allowed):
    app,db=setup(allowed)
    with patch.object(module,'persist_regulatory_xml_artifact',AsyncMock(return_value={'id':9,'official_generation':'BLOCKED'})) as persist:
        async with AsyncClient(transport=ASGITransport(app=app),base_url='http://test') as client:
            result=await client.post('/companies/42/payroll-regulatory-reports/8/internal-artifacts',json=payload())
    assert result.status_code==(201 if allowed else 403),result.text
    if allowed:
        assert persist.await_args.kwargs['company_id']==42 and persist.await_args.kwargs['report_id']==8
        assert persist.await_args.kwargs['actor_id']==7
        db.commit.assert_awaited_once()
    else:persist.assert_not_awaited();db.commit.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize('where',['source','commit'])
async def test_error_rolls_back_without_sql_parameters_or_identity_leak(where):
    app,db=setup(True)
    sensitive='SELECT private_salary WHERE taxpayer=0012345678 params=secret'
    if where=='commit':db.commit.side_effect=RuntimeError(sensitive)
    with patch.object(module,'persist_regulatory_xml_artifact',AsyncMock(
            side_effect=ValueError(sensitive) if where=='source' else None,return_value={'id':9})):
        async with AsyncClient(transport=ASGITransport(app=app),base_url='http://test') as client:
            result=await client.post('/companies/42/payroll-regulatory-reports/8/internal-artifacts',json=payload())
    assert result.status_code==(409 if where=='source' else 500)
    assert 'private_salary' not in result.text and '0012345678' not in result.text and 'secret' not in result.text
    db.rollback.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize('allowed',[False,True])
async def test_download_is_exact_retained_bytes_explicitly_internal(allowed):
    app,db=setup(allowed);raw=b'<DECLAR>SYNTHETIC exact historical bytes</DECLAR>'
    row=SimpleNamespace(xml_bytes=raw,source_snapshot={'reporting_month':'2026-09'},version=2,artifact_sha256='a'*64)
    with patch.object(module,'read_regulatory_artifact',AsyncMock(return_value=row)) as read:
        async with AsyncClient(transport=ASGITransport(app=app),base_url='http://test') as client:
            result=await client.get('/companies/42/payroll-regulatory-artifacts/9/internal.xml')
    assert result.status_code==(200 if allowed else 403)
    if allowed:
        assert result.content==raw and result.headers['x-erp-filing-status']=='BLOCKED'
        assert result.headers['cache-control']=='no-store' and 'INTERNAL_4DF_2026-09_v2.xml' in result.headers['content-disposition']
        assert read.await_args.kwargs=={'company_id':42,'artifact_id':9}
    else:read.assert_not_awaited()
    db.commit.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize('suffix',['','/internal.xml','/evidence'])
async def test_cross_company_and_missing_artifact_are_indistinguishable(suffix):
    app,db=setup(True)
    with patch.object(module,'read_regulatory_artifact',AsyncMock(side_effect=RegulatoryArtifactNotFound('private description'))):
        async with AsyncClient(transport=ASGITransport(app=app),base_url='http://test') as client:
            result=await client.get('/companies/42/payroll-regulatory-artifacts/9'+suffix)
    assert result.status_code==404 and 'private description' not in result.text
    db.commit.assert_not_awaited()

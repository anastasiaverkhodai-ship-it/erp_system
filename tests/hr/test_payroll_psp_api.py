"""PSP HTTP access, scope, document privacy and transaction boundaries.

All documents are synthetic. Database calls are mocked; PostgreSQL source,
independent-review and append-only guards belong to the separate E2E suite.
"""
from copy import deepcopy
from datetime import date, datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch
import base64

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from sqlalchemy.dialects import postgresql
from sqlalchemy.exc import DBAPIError

from app.api.deps import get_current_user
from app.api.v1 import payroll_psp as module
from app.core.database import get_db
from app.schemas.payroll_psp import PSPClaimCreate, PSPDocumentCreate
from app.services.payroll_psp_proof import (
    digest,
    document_proof_body,
    inspect_document_content,
)
from app.services.payroll_psp_resolver import PSPBlocked

PREFIX = '/companies/42/payroll-psp'
EMPLOYEE = 19
ACTOR = 7
DOCUMENT_ID = 11
CLAIM_ID = 13
DECISION_ID = 17
SECRET = b'SYNTHETIC PRIVATE DOCUMENT CONTENT - do not serialize into metadata'
STAMP = datetime(2026, 12, 8, 10, 0, tzinfo=timezone.utc)
DOCUMENT = {
    'request_key': 'synthetic-api-document',
    'document_kind': 'application',
    'subject_key': 'employee',
    'issued_on': '2026-09-01',
    'received_on': '2026-09-01',
    'internal_registration_id': 'SYNTHETIC-PSP-API-001',
    'source_kind': 'uploaded_copy',
    'content_media_type': 'text/plain',
}
CLAIM = {
    'request_key': 'synthetic-api-claim',
    'received_on': '2026-09-01',
    'event_kind': 'application',
    'facts': {
        'application_document_id': DOCUMENT_ID,
        'employer_elected': True,
        'grounds': [{'category': 'base'}],
        'prohibited_simultaneous_budget_income': False,
    },
}
REVIEW = {
    'decision': 'approved',
    'review_month': '2026-09-01',
    'review_reference': 'SYNTHETIC independent document review only',
}


def document_submission(content=SECRET):
    return {'data': deepcopy(DOCUMENT),
            'content_base64': base64.b64encode(content).decode('ascii')}


def document_row(*, paper=False):
    values = deepcopy(DOCUMENT)
    content = SECRET
    if paper:
        values.update(source_kind='paper_archive',
                      archive_reference='SYNTHETIC archival shelf 01')
        values.pop('content_media_type')
        content = None
    data = PSPDocumentCreate.model_validate(values)
    sha, size = inspect_document_content(data, content)
    body = document_proof_body(company_id=42, employee_id=EMPLOYEE,
        data=data, content_sha256=sha, content_size=size)
    return SimpleNamespace(**data.model_dump(), id=DOCUMENT_ID,
        company_id=42, employee_id=EMPLOYEE, created_by=ACTOR,
        created_at=STAMP, content_bytes=content, content_sha256=sha,
        content_size=size, source_evidence_snapshot=None,
        fingerprint=digest(body))


def claim_row():
    data = PSPClaimCreate.model_validate(CLAIM)
    payload = {'schema': 'synthetic-api-claim', 'data': data.model_dump(mode='json')}
    return SimpleNamespace(id=CLAIM_ID, company_id=42, employee_id=EMPLOYEE,
        revision=1, supersedes_id=None, received_on=date(2026, 9, 1),
        event_kind='application', payload=payload, fingerprint=digest(payload),
        created_by=ACTOR, created_at=STAMP)


def review_row():
    return SimpleNamespace(id=23, company_id=42, claim_id=CLAIM_ID,
        decision='approved', reviewed_by=29, reviewed_at=STAMP,
        review_reference=REVIEW['review_reference'],
        review_month=date(2026, 9, 1), normative_version='SYNTHETIC-CANDIDATE',
        normative_manifest_sha256='a' * 64)


def api_setup(*, allowed=True):
    api = FastAPI()
    api.include_router(module.router)
    db = AsyncMock()
    db.execute.return_value = SimpleNamespace(
        scalar_one_or_none=lambda: 1 if allowed else None)
    db.scalar.return_value = None
    api.dependency_overrides[get_current_user] = lambda: SimpleNamespace(id=ACTOR)

    async def session():
        yield db

    api.dependency_overrides[get_db] = session
    return api, db


def assert_private_content_absent(response):
    assert SECRET.decode() not in response.text
    assert base64.b64encode(SECRET).decode() not in response.text
    assert 'content_bytes' not in response.text
    assert 'content_base64' not in response.text


def assert_query_scope(statement, table, **expected):
    compiled = statement.compile(dialect=postgresql.dialect())
    predicates = str(statement.whereclause)
    for key, value in expected.items():
        assert table + '.' + key in predicates
        assert value in compiled.params.values()


# Execute the actual permission dependencies; a route may not fall through to
# any service/SELECT when the requested company grants no required permission.
@pytest.mark.asyncio
@pytest.mark.parametrize('method,path,payload,permission', [
    ('POST', '/employees/19/documents', document_submission(), 'employees.manage'),
    ('POST', '/employees/19/claims', CLAIM, 'employees.manage'),
    ('POST', '/claims/13/review', REVIEW, 'employees.manage'),
    ('GET', '/employees/19/documents/11', None, 'employees.read'),
    ('GET', '/employees/19/documents/11/content', None, 'employees.read'),
    ('GET', '/claims/13', None, 'employees.read'),
    ('GET', '/decisions/17', None, 'employees.read'),
])
async def test_company_permission_denial_never_reads_or_writes_private_records(
        method, path, payload, permission):
    api, db = api_setup(allowed=False)
    with patch.object(module, 'register_psp_document', AsyncMock()) as documents, \
         patch.object(module, 'create_psp_claim', AsyncMock()) as claims, \
         patch.object(module, 'review_psp_claim', AsyncMock()) as reviews:
        async with AsyncClient(transport=ASGITransport(app=api), base_url='http://test') as client:
            response = await client.request(method, PREFIX + path, json=payload)
    assert response.status_code == 403
    assert_private_content_absent(response)
    documents.assert_not_awaited()
    claims.assert_not_awaited()
    reviews.assert_not_awaited()
    db.scalar.assert_not_awaited()
    db.commit.assert_not_awaited()
    permission_query = db.execute.await_args.args[0]
    params = permission_query.compile().params.values()
    assert 42 in params and ACTOR in params and permission in params
    assert 'user_company_roles.is_active IS true' in str(permission_query)


@pytest.mark.asyncio
async def test_uploaded_document_forwards_path_scope_and_returns_only_manifest():
    api, db = api_setup()
    row = document_row()
    with patch.object(module, 'register_psp_document', AsyncMock(return_value=row)) as service:
        async with AsyncClient(transport=ASGITransport(app=api), base_url='http://test') as client:
            response = await client.post(PREFIX + '/employees/19/documents',
                                         json=document_submission())
    assert response.status_code == 201, response.text
    args = service.await_args
    assert args.args == (db,)
    assert args.kwargs['company_id'] == 42
    assert args.kwargs['employee_id'] == EMPLOYEE
    assert args.kwargs['actor_id'] == ACTOR
    assert args.kwargs['content_bytes'] == SECRET
    assert args.kwargs['data'].request_key == DOCUMENT['request_key']
    body = response.json()
    assert body['content_available'] is True
    assert body['body']['content_sha256'] == row.content_sha256
    assert body['body']['content_size'] == len(SECRET)
    assert body['body']['company_id'] == 42
    assert body['body']['employee_id'] == EMPLOYEE
    assert body['fingerprint'] == row.fingerprint
    assert_private_content_absent(response)
    db.commit.assert_awaited_once()
    db.rollback.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize('encoded', ['%%%SYNTHETIC_INVALID%%%', 'U1lOVEhFVElDX'])
async def test_invalid_base64_rolls_back_before_document_service(encoded):
    api, db = api_setup()
    payload = document_submission()
    payload['content_base64'] = encoded
    with patch.object(module, 'register_psp_document', AsyncMock()) as service:
        async with AsyncClient(transport=ASGITransport(app=api), base_url='http://test') as client:
            response = await client.post(PREFIX + '/employees/19/documents', json=payload)
    assert response.status_code == 409
    assert response.json() == {'detail': 'INVALID_DOCUMENT_ENCODING'}
    assert encoded not in response.text
    service.assert_not_awaited()
    db.commit.assert_not_awaited()
    db.rollback.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize('suffix,table,scope', [
    ('/employees/19/documents/11', 'payroll_psp_documents',
     {'company_id': 42, 'employee_id': EMPLOYEE, 'id': DOCUMENT_ID}),
    ('/employees/19/documents/11/content', 'payroll_psp_documents',
     {'company_id': 42, 'employee_id': EMPLOYEE, 'id': DOCUMENT_ID}),
    ('/claims/13', 'payroll_psp_claims', {'company_id': 42, 'id': CLAIM_ID}),
    ('/decisions/17', 'payroll_psp_monthly_decisions', {'company_id': 42, 'id': DECISION_ID}),
])
async def test_unavailable_records_are_404_and_queries_preserve_path_scope(suffix, table, scope):
    api, db = api_setup()
    async with AsyncClient(transport=ASGITransport(app=api), base_url='http://test') as client:
        response = await client.get(PREFIX + suffix)
    assert response.status_code == 404
    db.scalar.assert_awaited_once()
    assert_query_scope(db.scalar.await_args.args[0], table, **scope)
    db.commit.assert_not_awaited()
    assert_private_content_absent(response)


@pytest.mark.asyncio
async def test_document_metadata_omits_bytes_and_download_has_private_headers():
    api, db = api_setup()
    db.scalar.return_value = document_row()
    async with AsyncClient(transport=ASGITransport(app=api), base_url='http://test') as client:
        metadata = await client.get(PREFIX + '/employees/19/documents/11')
        download = await client.get(PREFIX + '/employees/19/documents/11/content')
    assert metadata.status_code == 200
    assert_private_content_absent(metadata)
    assert download.status_code == 200
    assert download.content == SECRET
    assert download.headers['content-type'].startswith('text/plain')
    assert download.headers['cache-control'] == 'no-store'
    assert download.headers['x-content-type-options'] == 'nosniff'
    assert download.headers['content-disposition'] == 'attachment; filename="psp-document-11.txt"'
    for call in db.scalar.await_args_list:
        assert_query_scope(call.args[0], 'payroll_psp_documents',
                           company_id=42, employee_id=EMPLOYEE, id=DOCUMENT_ID)
    db.commit.assert_not_awaited()


@pytest.mark.asyncio
async def test_paper_archive_has_manifest_but_cannot_fabricate_download():
    api, db = api_setup()
    db.scalar.return_value = document_row(paper=True)
    async with AsyncClient(transport=ASGITransport(app=api), base_url='http://test') as client:
        metadata = await client.get(PREFIX + '/employees/19/documents/11')
        download = await client.get(PREFIX + '/employees/19/documents/11/content')
    assert metadata.status_code == 200
    assert metadata.json()['content_available'] is False
    assert metadata.json()['body']['content_sha256'] is None
    assert download.status_code == 404
    assert_private_content_absent(metadata)
    assert_private_content_absent(download)
    db.commit.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize('suffix', ['', '/content'])
@pytest.mark.parametrize('tamper,code', [
    ('bytes', 'DOCUMENT_BYTES_FINGERPRINT_MISMATCH'),
    ('metadata', 'DOCUMENT_METADATA_FINGERPRINT_MISMATCH'),
])
async def test_tampered_copy_never_leaves_metadata_or_download_endpoint(suffix, tamper, code):
    api, db = api_setup()
    row = document_row()
    if tamper == 'bytes':
        row.content_bytes += b' synthetic tamper'
    else:
        row.document_number = 'SYNTHETIC changed after fingerprint'
    db.scalar.return_value = row
    async with AsyncClient(transport=ASGITransport(app=api), base_url='http://test') as client:
        response = await client.get(PREFIX + '/employees/19/documents/11' + suffix)
    assert response.status_code == 409
    assert response.json() == {'detail': code}
    assert_private_content_absent(response)
    db.commit.assert_not_awaited()


@pytest.mark.asyncio
async def test_claim_creation_passes_employee_scope_without_self_approving_rules():
    api, db = api_setup()
    row = claim_row()
    with patch.object(module, 'create_psp_claim', AsyncMock(return_value=row)) as service:
        async with AsyncClient(transport=ASGITransport(app=api), base_url='http://test') as client:
            response = await client.post(PREFIX + '/employees/19/claims', json=CLAIM)
    assert response.status_code == 201, response.text
    assert service.await_args.args == (db,)
    assert service.await_args.kwargs['company_id'] == 42
    assert service.await_args.kwargs['employee_id'] == EMPLOYEE
    assert service.await_args.kwargs['actor_id'] == ACTOR
    assert service.await_args.kwargs['data'].facts.application_document_id == DOCUMENT_ID
    assert response.json()['normative_rules_approval'] is False
    assert response.json()['review'] is None
    assert_query_scope(db.scalar.await_args.args[0], 'payroll_psp_claim_reviews',
                       company_id=42, claim_id=CLAIM_ID)
    db.commit.assert_awaited_once()
    db.rollback.assert_not_awaited()


@pytest.mark.asyncio
async def test_review_uses_path_claim_and_company_and_keeps_normative_approval_false():
    api, db = api_setup()
    db.scalar.side_effect = [claim_row(), review_row()]
    with patch.object(module, 'review_psp_claim', AsyncMock()) as service:
        async with AsyncClient(transport=ASGITransport(app=api), base_url='http://test') as client:
            response = await client.post(PREFIX + '/claims/13/review', json=REVIEW)
    assert response.status_code == 201, response.text
    assert service.await_args.args == (db,)
    assert service.await_args.kwargs['company_id'] == 42
    assert service.await_args.kwargs['claim_id'] == CLAIM_ID
    assert service.await_args.kwargs['actor_id'] == ACTOR
    assert service.await_args.kwargs['data'].decision == 'approved'
    assert_query_scope(db.scalar.await_args_list[0].args[0], 'payroll_psp_claims',
                       company_id=42, id=CLAIM_ID)
    assert_query_scope(db.scalar.await_args_list[1].args[0], 'payroll_psp_claim_reviews',
                       company_id=42, claim_id=CLAIM_ID)
    body = response.json()
    assert body['review']['reviewed_by'] == 29
    assert body['review']['normative_manifest_sha256'] == 'a' * 64
    assert body['normative_rules_approval'] is False
    db.commit.assert_awaited_once()
    db.rollback.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize('endpoint', ['document', 'claim', 'review'])
@pytest.mark.parametrize('failure_at', ['service', 'commit'])
async def test_database_errors_rollback_without_sql_parameters_or_file_bytes(endpoint, failure_at):
    api, db = api_setup()
    error = DBAPIError('INSERT INTO payroll_psp_documents (content_bytes) VALUES (:private)',
        {'private': SECRET, 'private_encoded': base64.b64encode(SECRET).decode()},
        RuntimeError('SYNTHETIC database detail containing private parameters'))
    db.scalar.side_effect = [claim_row(), review_row()] if endpoint == 'review' else [None]
    if failure_at == 'commit':
        db.commit.side_effect = error
    cases = {
        'document': ('register_psp_document', '/employees/19/documents', document_submission(), document_row()),
        'claim': ('create_psp_claim', '/employees/19/claims', CLAIM, claim_row()),
        'review': ('review_psp_claim', '/claims/13/review', REVIEW, review_row()),
    }
    service_name, path, payload, row = cases[endpoint]
    service = AsyncMock(return_value=row, side_effect=error if failure_at == 'service' else None)
    with patch.object(module, service_name, service):
        async with AsyncClient(transport=ASGITransport(app=api), base_url='http://test') as client:
            response = await client.post(PREFIX + path, json=payload)
    assert response.status_code == 409, response.text
    assert response.json() == {'detail': 'PSP_DOCUMENT_OR_HISTORY_CONSTRAINT'}
    assert_private_content_absent(response)
    assert 'INSERT' not in response.text
    assert 'private_encoded' not in response.text
    assert 'database detail' not in response.text
    db.rollback.assert_awaited_once()
    if failure_at == 'service':
        db.commit.assert_not_awaited()
    else:
        db.commit.assert_awaited_once()


@pytest.mark.asyncio
async def test_blocked_document_exposes_only_stable_code_not_private_service_detail():
    api, db = api_setup()
    with patch.object(module, 'register_psp_document', AsyncMock(
            side_effect=PSPBlocked('DOCUMENT_CONTENT_TYPE_MISMATCH', SECRET.decode()))):
        async with AsyncClient(transport=ASGITransport(app=api), base_url='http://test') as client:
            response = await client.post(PREFIX + '/employees/19/documents', json=document_submission())
    assert response.status_code == 409
    assert response.json() == {'detail': 'DOCUMENT_CONTENT_TYPE_MISMATCH'}
    assert_private_content_absent(response)
    db.rollback.assert_awaited_once()
    db.commit.assert_not_awaited()


@pytest.mark.asyncio
async def test_unexpected_commit_error_is_rolled_back_without_document_in_http_body():
    api, db = api_setup()
    db.commit.side_effect = RuntimeError(SECRET.decode())
    with patch.object(module, 'register_psp_document', AsyncMock(return_value=document_row())):
        async with AsyncClient(transport=ASGITransport(app=api, raise_app_exceptions=False),
                               base_url='http://test') as client:
            response = await client.post(PREFIX + '/employees/19/documents', json=document_submission())
    assert response.status_code == 500
    assert_private_content_absent(response)
    db.commit.assert_awaited_once()
    db.rollback.assert_awaited_once()

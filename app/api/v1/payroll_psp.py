"""Company-scoped documentary PSP claims and immutable monthly decisions."""
import base64
import binascii
from fastapi import APIRouter, Depends, HTTPException, Response
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import select
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession
from app.core.database import get_db
from app.api.permissions import require_company_permission
from app.models.user import User
from app.models.payroll_psp import (PayrollPSPDocument as Document, PayrollPSPClaim as Claim,
    PayrollPSPClaimReview as Review, PayrollPSPMonthlyDecision as Decision)
from app.schemas.payroll_psp import PSPDocumentCreate, PSPClaimCreate, PSPClaimReviewCreate
from app.services.payroll_psp_claim_service import register_psp_document, create_psp_claim, review_psp_claim
from app.services.payroll_psp_proof import document_manifest_entry, MAX_DOCUMENT_BYTES
from app.services.payroll_psp_resolver import PSPBlocked

router=APIRouter(prefix='/companies/{company_id}/payroll-psp', tags=['Payroll PSP'])


class DocumentSubmission(BaseModel):
    model_config=ConfigDict(extra='forbid')
    data: PSPDocumentCreate
    content_base64: str | None=Field(default=None, max_length=((MAX_DOCUMENT_BYTES+2)//3)*4)


def _document_response(row):
    entry=document_manifest_entry(row)
    return dict(entry, employee_id=row.employee_id, created_by=row.created_by,
        created_at=row.created_at, content_available=row.content_bytes is not None)


async def _claim_response(db, row):
    review=await db.scalar(select(Review).where(Review.company_id==row.company_id, Review.claim_id==row.id))
    return dict(id=row.id, company_id=row.company_id, employee_id=row.employee_id,
        revision=row.revision, supersedes_id=row.supersedes_id, received_on=row.received_on,
        event_kind=row.event_kind, payload=row.payload, fingerprint=row.fingerprint,
        created_by=row.created_by, created_at=row.created_at,
        review=None if review is None else dict(id=review.id, decision=review.decision,
            reviewed_by=review.reviewed_by, reviewed_at=review.reviewed_at,
            review_reference=review.review_reference, review_month=review.review_month,
            normative_version=review.normative_version,
            normative_manifest_sha256=review.normative_manifest_sha256),
        normative_rules_approval=False)


def _conflict(exc):
    # Database exception strings can contain INSERT parameters, including file
    # bytes. Never put them into a document API response or diagnostic payload.
    return HTTPException(status_code=409, detail=exc.code if isinstance(exc, PSPBlocked)
                         else 'PSP_DOCUMENT_OR_HISTORY_CONSTRAINT')


@router.post('/employees/{employee_id}/documents', status_code=201)
async def register_document(company_id:int, employee_id:int, data:DocumentSubmission,
    db:AsyncSession=Depends(get_db), actor:User=Depends(require_company_permission('employees.manage'))):
    try:
        content=None
        if data.content_base64 is not None:
            try:
                content=base64.b64decode(data.content_base64, validate=True)
            except (ValueError, binascii.Error) as exc:
                raise PSPBlocked('INVALID_DOCUMENT_ENCODING') from exc
        row=await register_psp_document(db, company_id=company_id, employee_id=employee_id,
            data=data.data, actor_id=actor.id, content_bytes=content)
        result=_document_response(row)
        await db.commit()
        return result
    except (PSPBlocked, DBAPIError) as exc:
        await db.rollback()
        raise _conflict(exc) from exc
    except Exception:
        await db.rollback()
        raise


@router.get('/employees/{employee_id}/documents/{document_id}')
async def read_document(company_id:int, employee_id:int, document_id:int,
    db:AsyncSession=Depends(get_db), actor:User=Depends(require_company_permission('employees.read'))):
    row=await db.scalar(select(Document).where(Document.company_id==company_id,
        Document.employee_id==employee_id, Document.id==document_id))
    if row is None:
        raise HTTPException(status_code=404, detail='PSP document not found')
    try:
        return _document_response(row)
    except PSPBlocked as exc:
        raise _conflict(exc) from exc


@router.get('/employees/{employee_id}/documents/{document_id}/content')
async def read_document_content(company_id:int, employee_id:int, document_id:int,
    db:AsyncSession=Depends(get_db), actor:User=Depends(require_company_permission('employees.read'))):
    row=await db.scalar(select(Document).where(Document.company_id==company_id,
        Document.employee_id==employee_id, Document.id==document_id))
    if row is None or row.content_bytes is None:
        raise HTTPException(status_code=404, detail='PSP document copy not found')
    try:
        document_manifest_entry(row)
    except PSPBlocked as exc:
        raise _conflict(exc) from exc
    extension={'application/pdf':'pdf','image/png':'png','image/jpeg':'jpg','text/plain':'txt'}[row.content_media_type]
    return Response(content=row.content_bytes, media_type=row.content_media_type,
        headers={'Content-Disposition':f'attachment; filename="psp-document-{row.id}.{extension}"',
                 'Cache-Control':'no-store','X-Content-Type-Options':'nosniff'})


@router.post('/employees/{employee_id}/claims', status_code=201)
async def register_claim(company_id:int, employee_id:int, data:PSPClaimCreate,
    db:AsyncSession=Depends(get_db), actor:User=Depends(require_company_permission('employees.manage'))):
    try:
        row=await create_psp_claim(db, company_id=company_id, employee_id=employee_id, data=data, actor_id=actor.id)
        result=await _claim_response(db,row)
        await db.commit()
        return result
    except (PSPBlocked, DBAPIError) as exc:
        await db.rollback()
        raise _conflict(exc) from exc
    except Exception:
        await db.rollback()
        raise


@router.post('/claims/{claim_id}/review', status_code=201)
async def review_claim(company_id:int, claim_id:int, data:PSPClaimReviewCreate,
    db:AsyncSession=Depends(get_db), actor:User=Depends(require_company_permission('employees.manage'))):
    try:
        await review_psp_claim(db, company_id=company_id, claim_id=claim_id, data=data, actor_id=actor.id)
        row=await db.scalar(select(Claim).where(Claim.company_id==company_id,Claim.id==claim_id))
        result=await _claim_response(db,row)
        await db.commit()
        return result
    except (PSPBlocked, DBAPIError) as exc:
        await db.rollback()
        raise _conflict(exc) from exc
    except Exception:
        await db.rollback()
        raise


@router.get('/claims/{claim_id}')
async def read_claim(company_id:int, claim_id:int,
    db:AsyncSession=Depends(get_db), actor:User=Depends(require_company_permission('employees.read'))):
    row=await db.scalar(select(Claim).where(Claim.company_id==company_id,Claim.id==claim_id))
    if row is None:
        raise HTTPException(status_code=404,detail='PSP claim not found')
    return await _claim_response(db,row)


@router.get('/decisions/{decision_id}')
async def read_decision(company_id:int, decision_id:int,
    db:AsyncSession=Depends(get_db), actor:User=Depends(require_company_permission('employees.read'))):
    row=await db.scalar(select(Decision).where(Decision.company_id==company_id,Decision.id==decision_id))
    if row is None:
        raise HTTPException(status_code=404,detail='PSP monthly decision not found')
    return dict(id=row.id,employee_id=row.employee_id,payroll_period_id=row.payroll_period_id,
        income_month=row.income_month,source_snapshot=row.source_snapshot,
        source_scope_sha256=row.source_scope_sha256,decision=row.decision,decision_sha256=row.decision_sha256,
        normative_version=row.normative_version,normative_manifest_sha256=row.normative_manifest_sha256,
        created_by=row.created_by,created_at=row.created_at,normative_rules_approval=False)

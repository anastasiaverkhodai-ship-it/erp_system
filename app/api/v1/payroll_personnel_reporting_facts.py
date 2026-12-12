"""Private personnel fact intake; independent factual review is not filing approval."""
import base64
import binascii
from fastapi import APIRouter, Depends, HTTPException, Request, Response
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.exc import DBAPIError
from app.api.permissions import require_company_permission
from app.core.database import get_db
from app.models.user import User
from app.schemas.payroll_personnel_reporting_fact import PersonnelReportingFactCreate, PersonnelReportingFactReview
from app.services.payroll_personnel_reporting_fact_service import (
    MAX_DOCUMENT_BYTES, PersonnelFactError, create_personnel_reporting_fact,
    review_personnel_reporting_fact, get_personnel_fact, personnel_fact_response,
)

router=APIRouter(prefix='/companies/{company_id}/employees/{employee_id}/payroll-reporting-facts',
    tags=['Payroll personnel reporting facts'])


def conflict(exc):
    # Never include DB statement parameters or document bytes in an HTTP error.
    return HTTPException(status_code=404 if str(exc)=='PERSONNEL_FACT_NOT_FOUND' else 409,
        detail=str(exc) if isinstance(exc,PersonnelFactError) else 'PERSONNEL_FACT_STORAGE_CONSTRAINT')


async def submission(request, *, document):
    try:
        # Bound document intake before JSON decoding; no sensitive raw input is
        # returned by FastAPI/Pydantic's default validation response.
        raw=await request.body()
        if len(raw)>((MAX_DOCUMENT_BYTES+2)//3)*4+20000:
            raise ValueError('oversize')
        import json
        body=json.loads(raw)
        if not isinstance(body,dict):raise ValueError('object required')
        if not document:return PersonnelReportingFactReview.model_validate(body)
        if set(body)-{'data','content_base64'} or 'data' not in body:raise ValueError('unknown submission fields')
        data=PersonnelReportingFactCreate.model_validate(body['data'])
        encoded=body.get('content_base64');content=None
        if encoded is not None:
            if not isinstance(encoded,str) or len(encoded)>((MAX_DOCUMENT_BYTES+2)//3)*4:
                raise ValueError('oversize')
            content=base64.b64decode(encoded,validate=True)
        return data,content
    except (ValueError,TypeError,binascii.Error) as exc:
        raise HTTPException(status_code=422,detail='INVALID_PERSONNEL_FACT_SUBMISSION') from exc


@router.post('',status_code=201)
async def create(company_id:int,employee_id:int,request:Request,db:AsyncSession=Depends(get_db),
        actor:User=Depends(require_company_permission('employees.manage'))):
    try:
        data,content=await submission(request,document=True)
        row=await create_personnel_reporting_fact(db,company_id=company_id,employee_id=employee_id,
            data=data,actor_id=actor.id,content_bytes=content)
        result=await personnel_fact_response(db,row)
        await db.commit();return result
    except (PersonnelFactError,DBAPIError) as exc:
        await db.rollback();raise conflict(exc) from exc
    except Exception:
        await db.rollback();raise


@router.post('/{fact_id}/review',status_code=201)
async def review(company_id:int,employee_id:int,fact_id:int,request:Request,db:AsyncSession=Depends(get_db),
        actor:User=Depends(require_company_permission('employees.manage'))):
    try:
        data=await submission(request,document=False)
        await review_personnel_reporting_fact(db,company_id=company_id,employee_id=employee_id,
            fact_id=fact_id,data=data,actor_id=actor.id)
        row=await get_personnel_fact(db,company_id=company_id,employee_id=employee_id,fact_id=fact_id)
        result=await personnel_fact_response(db,row)
        await db.commit();return result
    except (PersonnelFactError,DBAPIError) as exc:
        await db.rollback();raise conflict(exc) from exc
    except Exception:
        await db.rollback();raise


@router.get('/{fact_id}')
async def read(company_id:int,employee_id:int,fact_id:int,db:AsyncSession=Depends(get_db),
        actor:User=Depends(require_company_permission('employees.read'))):
    try:
        row=await get_personnel_fact(db,company_id=company_id,employee_id=employee_id,fact_id=fact_id)
        return await personnel_fact_response(db,row)
    except (PersonnelFactError,DBAPIError) as exc:
        raise conflict(exc) from exc


@router.get('/{fact_id}/content')
async def content(company_id:int,employee_id:int,fact_id:int,db:AsyncSession=Depends(get_db),
        actor:User=Depends(require_company_permission('employees.read'))):
    try:
        row=await get_personnel_fact(db,company_id=company_id,employee_id=employee_id,fact_id=fact_id)
        if row.document_content is None:raise HTTPException(status_code=404,detail='PERSONNEL_DOCUMENT_COPY_NOT_FOUND')
        media=row.payload['document']['content_media_type']
        extension={'application/pdf':'pdf','image/png':'png','image/jpeg':'jpg','text/plain':'txt'}[media]
        return Response(content=row.document_content,media_type=media,headers={'Cache-Control':'no-store',
            'X-Content-Type-Options':'nosniff','Content-Disposition':f'attachment; filename="personnel-fact-{row.id}.{extension}"'})
    except (PersonnelFactError,DBAPIError) as exc:
        raise conflict(exc) from exc

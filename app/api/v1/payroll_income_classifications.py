"""Company-scoped documentary classification without changing payroll history."""
from fastapi import APIRouter,Depends,HTTPException
from sqlalchemy import select
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession
from app.api.permissions import require_company_permission
from app.core.database import get_db
from app.models.user import User
from app.models.payroll_income_classification import PayrollIncomeClassificationRequest as Request,PayrollIncomeClassificationReview as Review
from app.schemas.payroll_income_classification import IncomeClassificationCreate
from app.services.payroll_income_classification_service import request_income_classification,review_income_classification

router=APIRouter(prefix='/companies/{company_id}/payroll-income-classifications',tags=['Payroll income classifications'])


async def response(db,row):
    review=await db.scalar(select(Review).where(Review.company_id==row.company_id,Review.request_id==row.id))
    return dict(id=row.id,company_id=row.company_id,employee_id=row.employee_id,payroll_period_id=row.payroll_period_id,
        line_id=row.line_id,payload=row.payload,source_snapshot=row.source_snapshot,source_sha256=row.source_sha256,
        status='approved' if review else 'pending_review',review_id=review.id if review else None,
        reviewed_by=review.reviewed_by if review else None)


def failure(exc):
    return HTTPException(409,detail='INCOME_CLASSIFICATION_HISTORY_CONSTRAINT' if isinstance(exc,DBAPIError) else str(exc))


@router.post('/requests',status_code=201)
async def create(company_id:int,data:IncomeClassificationCreate,db:AsyncSession=Depends(get_db),
    actor:User=Depends(require_company_permission('employees.manage'))):
    try:
        row=await request_income_classification(db,company_id=company_id,data=data,actor_id=actor.id)
        result=await response(db,row);await db.commit();return result
    except (ValueError,DBAPIError) as exc:
        await db.rollback();raise failure(exc) from exc
    except Exception:
        await db.rollback();raise


@router.post('/requests/{request_id}/review',status_code=201)
async def review(company_id:int,request_id:int,db:AsyncSession=Depends(get_db),
    actor:User=Depends(require_company_permission('employees.manage')),
    accountant:User=Depends(require_company_permission('journal_entries.create'))):
    try:
        row=await review_income_classification(db,company_id=company_id,request_id=request_id,actor_id=actor.id)
        result=dict(id=row.id,request_id=row.request_id,line_id=row.line_id,reviewed_by=row.reviewed_by,status='approved')
        await db.commit();return result
    except (ValueError,DBAPIError) as exc:
        await db.rollback();raise failure(exc) from exc
    except Exception:
        await db.rollback();raise


@router.get('/requests/{request_id}')
async def read(company_id:int,request_id:int,db:AsyncSession=Depends(get_db),
    actor:User=Depends(require_company_permission('employees.read'))):
    row=await db.scalar(select(Request).where(Request.company_id==company_id,Request.id==request_id))
    if row is None:raise HTTPException(404,detail='Income classification request not found')
    return await response(db,row)

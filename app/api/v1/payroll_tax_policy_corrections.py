"""Company-scoped review and execution of historical tax-policy corrections."""
from datetime import date
from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from app.core.database import get_db
from app.api.permissions import require_company_permission
from app.models.user import User
from app.models.payroll_tax_policy_correction import PayrollTaxPolicyCorrectionRequest as Request, PayrollTaxPolicyCorrectionReview as Review
from app.models.payroll_sick_correction_application import PayrollSickCorrectionApplication as Application
from app.schemas.payroll_tax_policy_correction import TaxPolicyCorrectionCreate
from app.services.payroll_tax_policy_correction_service import request_tax_policy_correction, apply_tax_policy_correction
from app.api.v1.payroll_sick_correction_applications import application_response, ERRORS, register_return

router=APIRouter(prefix='/companies/{company_id}/payroll-tax-policy-corrections',tags=['Payroll tax policy corrections'])


async def request_response(db,row):
    review=await db.scalar(select(Review).where(Review.company_id==row.company_id,Review.request_id==row.id))
    return dict(id=row.id,company_id=row.company_id,employee_id=row.employee_id,
        payroll_period_id=row.payroll_period_id,payload=row.payload,source_snapshot=row.source_snapshot,
        source_sha256=row.source_sha256,created_by=row.created_by,
        status='applied' if review else 'pending_review',
        reviewed_by=review.reviewed_by if review else None,
        application_id=review.application_id if review else None)


@router.post('/requests',status_code=201)
async def request(company_id:int,data:TaxPolicyCorrectionCreate,db:AsyncSession=Depends(get_db),
    actor:User=Depends(require_company_permission('employees.manage'))):
    try:
        row=await request_tax_policy_correction(db,company_id=company_id,data=data,actor_id=actor.id)
        result=await request_response(db,row)
        await db.commit();return result
    except ERRORS as exc:
        await db.rollback();raise HTTPException(status_code=409,detail=str(exc)) from exc
    except Exception:
        await db.rollback();raise


@router.get('/requests/{request_id}')
async def read_request(company_id:int,request_id:int,db:AsyncSession=Depends(get_db),
    actor:User=Depends(require_company_permission('employees.read'))):
    row=await db.scalar(select(Request).where(Request.company_id==company_id,Request.id==request_id))
    if row is None:
        raise HTTPException(status_code=404,detail='Tax policy correction request not found')
    return await request_response(db,row)


@router.post('/requests/{request_id}/apply',status_code=201)
async def apply(company_id:int,request_id:int,db:AsyncSession=Depends(get_db),
    actor:User=Depends(require_company_permission('employees.manage')),
    accountant:User=Depends(require_company_permission('journal_entries.create'))):
    try:
        row=await apply_tax_policy_correction(db,company_id=company_id,request_id=request_id,actor_id=actor.id)
        result=await application_response(db,row,as_of=row.correction_date)
        await db.commit();return result
    except ERRORS as exc:
        await db.rollback();raise HTTPException(status_code=409,detail=str(exc)) from exc
    except Exception:
        await db.rollback();raise


@router.get('/applications/{application_id}')
async def read_application(company_id:int,application_id:int,as_of:date|None=None,
    db:AsyncSession=Depends(get_db),actor:User=Depends(require_company_permission('employees.read'))):
    row=await db.scalar(select(Application).where(Application.company_id==company_id,
        Application.id==application_id,Application.source_kind=='tax_policy'))
    if row is None:
        raise HTTPException(status_code=404,detail='Tax policy correction application not found')
    return await application_response(db,row,as_of=as_of or date.today())


router.add_api_route('/returns',register_return,methods=['POST'],status_code=201)


@router.get('/applications/{application_id}/reconciliation')
async def read_reconciliation(company_id:int,application_id:int,db:AsyncSession=Depends(get_db),
    actor:User=Depends(require_company_permission('employees.read'))):
    from app.services.payroll_tax_policy_correction_projection import tax_policy_correction_reconciliation
    try:
        return await tax_policy_correction_reconciliation(db,company_id=company_id,application_id=application_id)
    except ERRORS as exc:
        raise HTTPException(status_code=409,detail=str(exc)) from exc

"""Actual proof and financial recovery; no route accepts an APPROVED flag."""
from datetime import date
from fastapi import APIRouter,Depends,HTTPException
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from app.core.database import get_db
from app.api.permissions import require_company_permission
from app.models.user import User
from app.models.payroll_psp_recovery import PayrollPSPRecoveryCase as Case,PayrollPSPRecoveryReview as Review
from app.schemas.payroll_psp_recovery import RecoveryEvidenceCreate,RecoveryCaseCreate,RecoveryReviewCreate,RecoveryCollectionCreate,RecoveryExternalEventCreate,RestorationCreate,RecoveryReversalCreate
from app.services.payroll_psp_recovery_service import register_recovery_evidence,request_recovery_case,review_recovery_case,recovery_position
from app.services.payroll_psp_recovery_collection import collect_recovery_from_salary
from app.services.payroll_psp_recovery_external import record_external_recovery_event
from app.services.payroll_psp_restoration_service import create_restoration_proof
from app.services.payroll_tax_policy_correction_source import snapshot_row,canonical
from app.services.payroll_disbursement_service import PayrollDisbursementError
from app.services.accounting_posting import AccountingPostingError
from app.services.accounting_reversal import AccountingReversalError
ERRORS=(ValueError,PayrollDisbursementError,AccountingPostingError,AccountingReversalError)

router=APIRouter(prefix='/companies/{company_id}/payroll-psp-recovery',tags=['Payroll PSP recovery'])

async def write(db,operation,**kwargs):
 try:
  row=await operation(db,**kwargs);result=snapshot_row(row);await db.commit();return result
 except ERRORS as exc:
  await db.rollback();raise HTTPException(status_code=409,detail=str(exc)) from exc
 except Exception:
  await db.rollback();raise

@router.post('/employees/{employee_id}/evidence',status_code=201)
async def evidence(company_id:int,employee_id:int,data:RecoveryEvidenceCreate,db:AsyncSession=Depends(get_db),actor:User=Depends(require_company_permission('employees.manage'))):
 return await write(db,register_recovery_evidence,company_id=company_id,employee_id=employee_id,data=data,actor_id=actor.id)

@router.post('/cases',status_code=201)
async def request(company_id:int,data:RecoveryCaseCreate,db:AsyncSession=Depends(get_db),actor:User=Depends(require_company_permission('employees.manage'))):
 return await write(db,request_recovery_case,company_id=company_id,data=data,actor_id=actor.id)

@router.post('/cases/{case_id}/review',status_code=201)
async def review(company_id:int,case_id:int,data:RecoveryReviewCreate,db:AsyncSession=Depends(get_db),actor:User=Depends(require_company_permission('employees.manage')),accountant:User=Depends(require_company_permission('journal_entries.create')),approval:User=Depends(require_company_permission('journal_entries.approve'))):
 return await write(db,review_recovery_case,company_id=company_id,case_id=case_id,data=data,actor_id=actor.id)

@router.post('/cases/{case_id}/collections',status_code=201)
async def collect(company_id:int,case_id:int,data:RecoveryCollectionCreate,db:AsyncSession=Depends(get_db),actor:User=Depends(require_company_permission('employees.manage')),accountant:User=Depends(require_company_permission('journal_entries.create')),approval:User=Depends(require_company_permission('journal_entries.approve'))):
 return await write(db,collect_recovery_from_salary,company_id=company_id,case_id=case_id,data=data,actor_id=actor.id)

@router.post('/cases/{case_id}/external-events',status_code=201)
async def external(company_id:int,case_id:int,data:RecoveryExternalEventCreate,db:AsyncSession=Depends(get_db),actor:User=Depends(require_company_permission('employees.manage')),accountant:User=Depends(require_company_permission('journal_entries.create')),approval:User=Depends(require_company_permission('journal_entries.approve'))):
 return await write(db,record_external_recovery_event,company_id=company_id,case_id=case_id,data=data,actor_id=actor.id)

@router.post('/cases/{case_id}/restoration-proofs',status_code=201)
async def restore(company_id:int,case_id:int,data:RestorationCreate,db:AsyncSession=Depends(get_db),actor:User=Depends(require_company_permission('employees.manage'))):
 return await write(db,create_restoration_proof,company_id=company_id,case_id=case_id,data=data,actor_id=actor.id)

@router.get('/cases/{case_id}')
async def read(company_id:int,case_id:int,as_of:date,db:AsyncSession=Depends(get_db),actor:User=Depends(require_company_permission('employees.read'))):
 from dataclasses import asdict
 case=await db.scalar(select(Case).where(Case.company_id==company_id,Case.id==case_id))
 if case is None:raise HTTPException(status_code=404,detail='Recovery case not found')
 reviewed=await db.scalar(select(Review.id).where(Review.company_id==company_id,Review.case_id==case_id))
 if reviewed is None:return {'case':snapshot_row(case),'status':'pending_review'}
 try:
  _,review,debt,events,state=await recovery_position(db,company_id=company_id,case_id=case_id,as_of=as_of)
  return canonical({'case':snapshot_row(case),'review':snapshot_row(review),'events':[snapshot_row(e) for e in events],'position':asdict(state),'as_of':as_of})
 except ValueError as exc:raise HTTPException(status_code=409,detail=str(exc)) from exc


@router.post('/cases/{case_id}/reversals',status_code=201)
async def reverse(company_id:int,case_id:int,data:RecoveryReversalCreate,db:AsyncSession=Depends(get_db),actor:User=Depends(require_company_permission('employees.manage')),accountant:User=Depends(require_company_permission('journal_entries.create')),reversal:User=Depends(require_company_permission('journal_entries.reverse'))):
 from app.services.payroll_psp_recovery_reversal import reverse_recovery_event
 return await write(db,reverse_recovery_event,company_id=company_id,case_id=case_id,data=data,actor_id=actor.id)


@router.get('/cases/{case_id}/personal-reconciliation')
async def personal_reconciliation(
    company_id: int, case_id: int, as_of: date,
    db: AsyncSession = Depends(get_db),
    actor: User = Depends(require_company_permission('employees.read')),
    accountant: User = Depends(require_company_permission('journal_entries.read')),
):
    """Match retained evidence and employer liabilities without applying a payment."""
    from app.services.accounting_account_role_resolver import AccountingAccountRoleResolutionError
    from app.services.payroll_psp_personal_reconciliation import reconcile_personal_repayment
    from app.services.payroll_psp_recovery_plan import RecoveryError
    try:
        return await reconcile_personal_repayment(db, company_id=company_id, case_id=case_id, as_of=as_of)
    except RecoveryError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except (ValueError, AccountingAccountRoleResolutionError) as exc:
        # Deserialization errors may embed content from restricted evidence.
        raise HTTPException(status_code=409, detail='Personal repayment source requires review') from exc


@router.post('/cases/{case_id}/personal-budget-comparison')
async def personal_budget_comparison(
    company_id: int, case_id: int, as_of: date, data: dict,
    db: AsyncSession = Depends(get_db),
    actor: User = Depends(require_company_permission('employees.read')),
    accountant: User = Depends(require_company_permission('journal_entries.read')),
):
    """Compare transcribed credits with retained documents. No settlement or journal."""
    from pydantic import ValidationError
    from app.schemas.payroll_psp_budget_comparison import BudgetComparison
    from app.services.accounting_account_role_resolver import AccountingAccountRoleResolutionError
    from app.services.payroll_psp_budget_comparison import compare_budget_credits
    from app.services.payroll_psp_recovery_plan import RecoveryError
    try:
        # Keep document contents and personal identifiers out of validation responses.
        command = BudgetComparison.model_validate(data)
    except ValidationError as exc:
        raise HTTPException(status_code=422, detail='Invalid budget comparison fields') from exc
    try:
        return await compare_budget_credits(db, company_id=company_id, case_id=case_id, as_of=as_of, data=command)
    except RecoveryError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except (ValueError, AccountingAccountRoleResolutionError) as exc:
        raise HTTPException(status_code=409, detail='Budget comparison sources require review') from exc

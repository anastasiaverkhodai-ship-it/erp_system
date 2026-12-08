"""One company-authorized endpoint executes the whole reviewed PSP batch."""
from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.permissions import require_company_permission
from app.core.database import get_db
from app.models.user import User
from app.api.v1.payroll_tax_policy_corrections import request_response
from app.api.v1.payroll_sick_correction_applications import application_response, ERRORS
from app.schemas.payroll_psp_recalculation import PSPRecalculationCreate
from app.services.payroll_psp_recalculation_service import request_psp_recalculation, apply_psp_recalculation

router = APIRouter(prefix='/companies/{company_id}/payroll-psp-recalculations',
                   tags=['Payroll PSP recalculations'])


def _failure(exc):
    # A deferred constraint may include sensitive financial/document parameters.
    return HTTPException(status_code=409, detail=(
        'PSP_RECALCULATION_HISTORY_CONSTRAINT' if isinstance(exc, DBAPIError) else str(exc)))


@router.post('/requests', status_code=201)
async def request(company_id: int, data: PSPRecalculationCreate,
                  db: AsyncSession = Depends(get_db),
                  actor: User = Depends(require_company_permission('employees.manage'))):
    try:
        rows = await request_psp_recalculation(db, company_id=company_id, data=data, actor_id=actor.id)
        result = dict(anchor_request_id=rows[0].id,
                      requests=[await request_response(db, row) for row in rows])
        await db.commit()
        return result
    except (*ERRORS, DBAPIError) as exc:
        await db.rollback()
        raise _failure(exc) from exc
    except Exception:
        await db.rollback()
        raise


@router.post('/requests/{anchor_request_id}/apply', status_code=201)
async def apply(company_id: int, anchor_request_id: int,
                db: AsyncSession = Depends(get_db),
                actor: User = Depends(require_company_permission('employees.manage')),
                accountant: User = Depends(require_company_permission('journal_entries.create'))):
    try:
        rows = await apply_psp_recalculation(db, company_id=company_id,
            anchor_request_id=anchor_request_id, actor_id=actor.id)
        result = dict(applications=[await application_response(db, row, as_of=row.correction_date)
                                    for row in rows])
        await db.commit()
        return result
    except (*ERRORS, DBAPIError) as exc:
        await db.rollback()
        raise _failure(exc) from exc
    except Exception:
        await db.rollback()
        raise

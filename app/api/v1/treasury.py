"""Internal treasury and bank controls. No external financial operations."""
from fastapi import APIRouter, HTTPException
from fastapi.responses import HTMLResponse
from sqlalchemy.exc import DBAPIError

from app.api.v1.management import Id, ManagementRoute, Session, Viewer, _access, _snapshot, internal_panel
from app.schemas.treasury import Decision, Horizon, Match, Request
from app.services import treasury as service
from app.services.bank_statement_reconciliation_service import BankStatementReconciliationError
from app.services.bank_statement_service import BankStatementError
from app.services.management_analysis import ManagementError
from app.services.payment_lifecycle_service import PaymentLifecycleError


class TreasuryRoute(ManagementRoute):
    invalid_input = "Перевірте дату, гривневу суму, контрагента й реквізити операції."
    unavailable = "Казначейство тимчасово недоступне."


router = APIRouter(tags=["Казначейство"], route_class=TreasuryRoute)
prefix = "/companies/{company_id}/treasury"


@router.get("/treasury/panel", response_class=HTMLResponse)
async def panel():
    return internal_panel("treasury")


@router.get(prefix + "/status")
async def status(company_id: Id, db: Session, access: Viewer):
    return await service.dashboard(db, access, Horizon())


@router.post(prefix + "/forecast")
async def forecast(company_id: Id, db: Session, access: Viewer, data: Horizon):
    return await service.dashboard(db, access, data)


async def _write(db, access, data, payment_id=None):
    company_id, actor_id = access.company.id, access.actor_id
    try:
        result = await service.transition(db, access, data, payment_id)
        await db.commit()
        return result
    except (BankStatementError, BankStatementReconciliationError) as error:
        await db.rollback()
        raise ManagementError("Звірте виписку, платіж та активні зіставлення.") from error
    except PaymentLifecycleError as error:
        await db.rollback()
        raise ManagementError("Перевірте статус платежу, реквізити, рахунки й обліковий період.") from error
    except DBAPIError as error:
        state = getattr(error.orig, "sqlstate", "")
        await db.rollback()
        if state == "P1717":
            raise HTTPException(409, "Платіж пов’язано з рішенням казначейства.") from None
        if state not in {"23505", "40001", "40P01"}:
            raise
        # The unique stream position prevents two concurrent approvals
        # consuming the same funds. A retry only returns an identical decision.
        await _snapshot(db)
        fresh = await _access(db, company_id, actor_id)
        service.authorize(fresh, data)
        result = await service.replay(db, fresh, data, payment_id)
        if result is None:
            raise ManagementError("Оновіть календар і перевірте стан заявки та номер платежу.") from None
        return result
    except Exception:
        await db.rollback()
        raise


@router.post(prefix + "/requests")
async def create(company_id: Id, db: Session, access: Viewer, data: Request):
    return await _write(db, access, data)


@router.post(prefix + "/payments/{payment_id}/actions")
async def decide(company_id: Id, payment_id: Id, db: Session, access: Viewer, data: Decision):
    return await _write(db, access, data, payment_id)


@router.post(prefix + "/reconcile")
async def match(company_id: Id, db: Session, access: Viewer, data: Match):
    return await _write(db, access, data)

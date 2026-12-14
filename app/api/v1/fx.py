"""Foreign currency accounting for ordinary enterprises. No payment transport."""
from fastapi import APIRouter, HTTPException
from fastapi.responses import HTMLResponse
from sqlalchemy.exc import DBAPIError

from app.api.v1.management import Id, ManagementRoute, Session, Viewer, _access, _snapshot, internal_panel
from app.schemas.fx import Cutoff, Operation, Post, Quote
from app.services import fx
from app.services.accounting_posting import AccountingPostingError
from app.services.accounting_reversal import AccountingReversalError
from app.services.fx_rates import RateError
from app.services.management_analysis import ManagementError


class FxRoute(ManagementRoute):
    invalid_input = "Перевірте підставу, дати, валюту, реквізити й точність сум."
    unavailable = "Валютний облік тимчасово недоступний."


router = APIRouter(tags=["Мультивалютність"], route_class=FxRoute)
prefix = "/companies/{company_id}/fx"


@router.get("/fx/panel", response_class=HTMLResponse)
async def panel():
    return internal_panel("fx")


@router.get(prefix + "/status")
async def status(company_id: Id, db: Session, access: Viewer):
    return (await fx.register(db, access, fx.today())).report()


@router.post(prefix + "/report")
async def report(company_id: Id, db: Session, access: Viewer, data: Cutoff):
    return (await fx.register(db, access, data.day)).report()


@router.post(prefix + "/quote")
async def quote(company_id: Id, db: Session, access: Viewer, data: Quote):
    try:
        return await fx.convert(db, access, data)
    except RateError as exc:
        raise ManagementError(str(exc)) from None


@router.post(prefix + "/preview")
async def preview(company_id: Id, db: Session, access: Viewer, data: Operation):
    try:
        return fx.preview(await fx.prepare(db, access, data))
    except RateError as exc:
        raise ManagementError(str(exc)) from None


@router.post(prefix + "/post")
async def post(company_id: Id, db: Session, access: Viewer, data: Post):
    actor = access.actor_id
    try:
        result = await fx.post(db, access, data)
        await db.commit()
        return result
    except RateError as exc:
        await db.rollback()
        raise ManagementError(str(exc)) from None
    except (AccountingPostingError, AccountingReversalError, HTTPException):
        await db.rollback()
        raise ManagementError("Звірте відкритий період та допустимість бухгалтерських проводок.") from None
    except DBAPIError as exc:
        await db.rollback()
        if getattr(exc.orig, "sqlstate", "") not in {"23505", "40001", "40P01", "23514"}:
            raise
        await _snapshot(db)
        fresh = await _access(db, company_id, actor)
        result = await fx.replay(db, fresh, data)
        if result is None:
            raise ManagementError("Оновіть валютний журнал і повторіть перевірку проводок.") from None
        return result
    except Exception:
        await db.rollback()
        raise

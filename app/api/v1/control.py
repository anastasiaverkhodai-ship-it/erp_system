"""No posting through this API. Decisions are enforced where the original operation commits."""
from fastapi import APIRouter, Query
from fastapi.responses import HTMLResponse
from sqlalchemy.exc import DBAPIError

from app.api.v1.management import Id, ManagementRoute, Session, Viewer, _access, _snapshot, internal_panel
from app.schemas.control import Decision
from app.services import control, control_audit
from app.services.management_analysis import ManagementError


class ControlRoute(ManagementRoute):
    invalid_input = "Перевірте номер запису, дію, суму та підставу рішення."
    unavailable = "Журнал внутрішнього контролю тимчасово недоступний."


router = APIRouter(tags=["Внутрішній контроль"], route_class=ControlRoute)
prefix = "/companies/{company_id}/control"


@router.get("/control/panel", response_class=HTMLResponse)
async def panel():
    return internal_panel("control")


@router.get(prefix + "/status")
async def status(company_id: Id, db: Session, access: Viewer):
    return await control.overview(db, access)


@router.get(prefix + "/history")
async def history(company_id: Id, db: Session, access: Viewer,
                  before: int | None = Query(None, gt=0, le=9223372036854775807),
                  entity: str | None = Query(None, min_length=1, max_length=255),
                  actor_id: int | None = Query(None, gt=0, le=2147483647)):
    access.check(*control.AUDIT)
    entries = await control_audit.history(db, company_id, before=before, limit=101,
                                          entity=entity, actor_id=actor_id)
    return dict(rows=entries[:100], next=entries[99]["id"] if len(entries) > 100 else None)


@router.post(prefix + "/actions")
async def act(company_id: Id, db: Session, access: Viewer, data: Decision):
    actor = access.actor_id
    try:
        result = await control.decide(db, access, data)
        await db.commit()
        return result
    except DBAPIError as exc:
        await db.rollback()
        if getattr(exc.orig, "sqlstate", "") not in {"23505", "40001", "40P01"}:
            raise
        await _snapshot(db)
        fresh = await _access(db, company_id, actor)
        result = await control.replay(db, fresh, data)
        if result is None:
            raise ManagementError("Є нові зміни. Повторно перевірте запит.") from None
        return result
    except Exception:
        await db.rollback()
        raise

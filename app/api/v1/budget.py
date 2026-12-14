"""Budget endpoints share the management report snapshot, access and browser policy."""
from fastapi import APIRouter
from fastapi.responses import HTMLResponse
from sqlalchemy.exc import DBAPIError

from app.api.v1.management import (
    Id, ManagementRoute, Session, Viewer, _access, _snapshot, internal_panel,
)
from app.schemas.budget import Cutoff, PlanInput, SavePlan
from app.services import budget as service
from app.services.budget_analysis import canonical, preview


class BudgetRoute(ManagementRoute):
    invalid_input = "Перевірте рік, сценарій, суми всіх 12 місяців і причину зміни."
    unavailable = "Бюджетування тимчасово недоступне."


router = APIRouter(tags=["Бюджетування"], route_class=BudgetRoute)
prefix = "/companies/{company_id}/budget"
_WRITE = "journal_entries.approve"


@router.get("/budget/panel", response_class=HTMLResponse)
async def panel():
    return internal_panel("budget")


@router.get(prefix + "/status")
async def status(company_id: Id, db: Session, access: Viewer):
    return dict(company_id=company_id, company_name=access.company.name, can_save=_WRITE in access.rights,
                plans=await service.history(db, company_id))


@router.post(prefix + "/preview")
async def calculate(company_id: Id, access: Viewer, data: PlanInput):
    return preview(canonical(data))


@router.post(prefix + "/plans")
async def save(company_id: Id, db: Session, access: Viewer, data: SavePlan):
    access.check(_WRITE)
    actor_id = access.actor_id
    try:
        row = await service.save(db, company_id, actor_id, data)
        result = service.view(row)
        await db.commit()
        return result
    except DBAPIError as error:
        if getattr(error.orig, "sqlstate", "") not in {"23505", "40001"}:
            raise
        # A concurrent identical request can have completed after our snapshot.
        await db.rollback()
        await _snapshot(db)
        fresh = await _access(db, company_id, actor_id)
        fresh.check(_WRITE)
        row = await service.replay(db, company_id, actor_id, data)
        if not row:
            raise
        return service.view(row)


@router.get(prefix + "/plans/{plan_id}")
async def retrieve(company_id: Id, plan_id: Id, db: Session, access: Viewer):
    return service.view(await service.lookup(db, company_id, plan_id))


@router.post(prefix + "/plans/{plan_id}/analysis")
async def compare(company_id: Id, plan_id: Id, db: Session, access: Viewer, data: Cutoff):
    return await service.analysis(db, company_id, plan_id, data.through)

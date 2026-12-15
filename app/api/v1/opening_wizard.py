"""One checked cutover into an empty ledger. A preview never writes."""
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException

from app.api.deps import get_current_user
from app.api.v1.management import Id, ManagementRoute, Session, Viewer, _access
from app.models.user import User
from app.services import opening_wizard as service
from app.services.accounting_posting import AccountingPostingError
from app.services.opening_balance_service import OpeningBalanceError


class OpeningRoute(ManagementRoute):
    invalid_input = "Перевірте дати, суми, рахунки та реквізити первинних документів."
    unavailable = "Не вдалося перевірити залишки."


router = APIRouter(prefix="/companies/{company_id}/opening-wizard", tags=["Початкові залишки"],
                   route_class=OpeningRoute)


@router.get("")
async def overview(company_id: Id, access: Viewer, db: Session):
    try:
        return await service.overview(db, access)
    except OpeningBalanceError:
        raise HTTPException(409, "Не вдалося звірити історію залишків.") from None


@router.post("/preview")
async def preview(company_id: Id, data: service.Input, access: Viewer, db: Session):
    reply, _ = await service.check(db, access, data)
    return reply


@router.post("/post")
async def post(company_id: Id, data: service.Confirmation, db: Session,
               user: Annotated[User, Depends(get_current_user)]):
    try:
        access = await _access(db, company_id, user.id)
        reply, changed = await service.submit(db, access, data)
        if changed:
            await db.commit()
        else:
            await db.rollback()
    except (OpeningBalanceError, AccountingPostingError):
        await db.rollback()
        raise HTTPException(409, "Не вдалося провести залишки. Перевірте рахунки та деталізацію.") from None
    except Exception:
        await db.rollback()
        raise
    if changed:
        from app.services.desktop_backup import after_opening
        await after_opening()
    return reply

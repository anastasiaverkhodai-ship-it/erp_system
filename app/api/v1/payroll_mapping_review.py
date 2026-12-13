"""Internal, company-scoped recording of independent mapping decisions."""

from datetime import date
from pathlib import Path
import secrets
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Path as ApiPath, Query, Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.responses import HTMLResponse
from fastapi.routing import APIRoute
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import get_current_user
from app.core.database import get_db
from app.models.user import User
from app.schemas.payroll_mapping_review import (
    MappingDecision, ReviewEventRead, ReviewPolicyChange,
)
from app.services import payroll_mapping_review_service as reviews


class ProtectedReviewRoute(APIRoute):
    """Keep uploaded documents and personal claims out of validation responses."""

    def get_route_handler(self):
        handler = super().get_route_handler()

        async def protected(request: Request) -> Response:
            if request.method == "POST":
                length = request.headers.get("content-length", "")
                if not length.isdecimal() or len(length) > 10:
                    raise HTTPException(411, "Вкажіть розмір запиту.")
                if int(length) > 8 * 1024 * 1024:
                    raise HTTPException(413, "Завеликий запит.")
            try:
                response = await handler(request)
            except RequestValidationError:
                raise HTTPException(422, "Перевірте дані, дати й докази обраного способу.") from None
            except reviews.CandidateUnavailable:
                raise HTTPException(409, "Не вдалося звірити версію матеріалів.") from None
            response.headers["Cache-Control"] = "no-store"
            return response

        return protected


router = APIRouter(
    prefix="/companies/{company_id}/payroll-mapping-review",
    tags=["Перевірка правил зарплатної звітності"],
    route_class=ProtectedReviewRoute,
)
CompanyId = Annotated[int, ApiPath(gt=0, le=2147483647)]
Session = Annotated[AsyncSession, Depends(get_db)]
Actor = Annotated[User, Depends(get_current_user)]


async def allowed(company_id: CompanyId, db: Session, actor: Actor):
    permissions = await reviews.access(db, company_id, actor.id)
    if not permissions:
        raise HTTPException(403, "Недостатньо прав у цій компанії.")
    return permissions


Permissions = Annotated[set[str], Depends(allowed)]


@router.get("/panel", response_class=HTMLResponse, summary="Відкрити журнал незалежних рішень")
async def panel(company_id: CompanyId):
    # This public shell contains only a sign-in form and static assets.
    # All company data and actions require authentication and company RBAC.
    template = Path(__file__).resolve().parents[2] / "data/payroll_mapping_review.html"
    nonce = secrets.token_urlsafe(24)
    return HTMLResponse(template.read_text(encoding="utf-8").replace("__NONCE__", nonce), headers={
        "Content-Security-Policy": (
            f"default-src 'none'; script-src 'nonce-{nonce}'; style-src 'nonce-{nonce}'; "
            "connect-src 'self'; base-uri 'none'; form-action 'none'; frame-ancestors 'none'"
        ),
        "Referrer-Policy": "no-referrer",
        "X-Content-Type-Options": "nosniff",
    })


@router.get("", summary="Чинний режим, пакет полів та журнал компанії")
async def history(company_id: CompanyId, db: Session, permissions: Permissions,
                  before_id: int | None = Query(None, gt=0, le=2147483647)):
    return await reviews.history(db, company_id, permissions, before_id)


@router.get("/coverage", summary="Рішення за полями для місяця доходу й дати застосовності")
async def coverage(
    company_id: CompanyId, db: Session, permissions: Permissions,
    income_month: Annotated[str, Query(pattern=r"^[0-9]{4}-(0[1-9]|1[0-2])$")],
    effective_on: Annotated[str, Query(pattern=r"^[0-9]{4}-[0-9]{2}-[0-9]{2}$")],
):
    if reviews.RECORD_DECISION not in permissions:
        raise HTTPException(403, "Немає права переглядати рішення.")
    try:
        date.fromisoformat(income_month + "-01")
        day = date.fromisoformat(effective_on)
    except ValueError:
        raise HTTPException(422, "Перевірте місяць і дату.") from None
    return await reviews.coverage(db, company_id, income_month, day)


async def save(db, company_id, actor, command):
    try:
        event = await reviews.record(db, company_id, actor, command)
        response = ReviewEventRead.model_validate(event)
        await db.commit()
        return response
    except reviews.ReviewConflict as exc:
        await db.rollback()
        raise HTTPException(409, str(exc)) from None
    except DBAPIError as exc:
        await db.rollback()
        state = getattr(exc.orig, "sqlstate", None)
        if state == "42501":
            raise HTTPException(403, "Перевірте права у цій компанії.") from None
        if state in {"23505", "23514", "23503", "40001"}:
            raise HTTPException(409, "Конфлікт запису. Оновіть журнал.") from None
        raise


@router.post("/policy", response_model=ReviewEventRead, summary="Змінити спосіб погодження")
async def change_policy(company_id: CompanyId, command: ReviewPolicyChange,
                        db: Session, actor: Actor, permissions: Permissions):
    if reviews.SET_POLICY not in permissions:
        raise HTTPException(403, "Немає права змінювати режим.")
    return await save(db, company_id, actor, command)


@router.post("/decisions", response_model=ReviewEventRead, summary="Зареєструвати незалежний висновок")
async def record_decision(company_id: CompanyId, command: MappingDecision,
                          db: Session, actor: Actor, permissions: Permissions):
    if reviews.RECORD_DECISION not in permissions:
        raise HTTPException(403, "Немає права вносити рішення.")
    return await save(db, company_id, actor, command)

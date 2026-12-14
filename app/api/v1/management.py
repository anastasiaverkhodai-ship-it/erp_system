"""Management accounting. No posting, tax submission or master-data writes."""
from dataclasses import dataclass
import json
from pathlib import Path
import secrets
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Path as Param, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import HTMLResponse
from fastapi.routing import APIRoute
from sqlalchemy import select, text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import get_current_user
from app.core.database import get_db
from app.models.company import Company
from app.models.management import ManagementCenter, ManagementReport
from app.models.permission import Permission
from app.models.rbac import role_permissions
from app.models.user import User
from app.models.user_company import user_companies
from app.models.user_company_role import UserCompanyRole
from app.schemas.management import CenterInput, ReportInput, Review, SaveReport
from app.services import management as service
from app.services.management_analysis import ManagementError
from app.services.management_ledger import ManagementLedgerError
from app.services.management_sales import read_management_sales


def _unique(items):
    result = dict(items)
    if len(result) != len(items):
        raise ValueError()
    return result


class ManagementRoute(APIRoute):
    invalid_input = "Перевірте реквізити, дати, призначення і ваги розподілу."
    unavailable = "Управлінський облік тимчасово недоступний."

    def get_route_handler(self):
        handle = super().get_route_handler()

        async def route(request: Request):
            if request.method == "POST":
                if request.headers.get("content-type", "").split(";")[0].strip().lower() != "application/json":
                    raise HTTPException(415, "Очікується JSON.")
                size = request.headers.get("content-length", "")
                if not size.isascii() or not size.isdecimal() or len(size) > 10 or int(size) > 1048576:
                    raise HTTPException(413, "Перевірте розмір запиту.")
                raw = await request.body()
                try:
                    if len(raw) != int(size):
                        raise ValueError()
                    json.loads(raw.decode("utf-8"), object_pairs_hook=_unique)
                except (ValueError, RecursionError):
                    raise HTTPException(422, "Перевірте формат і повтори полів.") from None
            try:
                response = await handle(request)
            except RequestValidationError:
                raise HTTPException(422, self.invalid_input) from None
            except (ManagementError, ManagementLedgerError) as error:
                raise HTTPException(409, str(error)) from None
            except PermissionError:
                raise HTTPException(403, "Недостатньо прав для операції.") from None
            except (ValueError, ArithmeticError):
                raise HTTPException(409, "Не вдалося звірити дані розрахунку.") from None
            except DBAPIError as error:
                state = getattr(error.orig, "sqlstate", "")
                if state == "42501":
                    raise HTTPException(403, "Недостатньо прав у базі даних.") from None
                if state in {"23505", "23503", "23514", "40001", "40P01"}:
                    raise HTTPException(409, "Дані змінилися. Оновіть звіт.") from None
                raise HTTPException(500, self.unavailable) from None
            response.headers["Cache-Control"] = "no-store"
            response.headers["X-Content-Type-Options"] = "nosniff"
            return response
        return route


router = APIRouter(tags=["Управлінський облік"], route_class=ManagementRoute)
prefix = "/companies/{company_id}/management"
Id = Annotated[int, Param(gt=0, le=2147483647)]
Session = Annotated[AsyncSession, Depends(get_db)]
_SALES = {"products.read", "counterparties.read", "documents.read", "trade_documents.read",
          "trade_documents.allocations.read"}


@router.get("/management/panel", response_class=HTMLResponse)
async def panel():
    return internal_panel("management")


def internal_panel(name):
    assets = Path(__file__).resolve().parents[2] / "data"
    nonce = secrets.token_urlsafe(24)
    html = (assets / f"{name}.html").read_text(encoding="utf-8")
    script = (assets / f"{name}.js").read_text(encoding="utf-8")
    return HTMLResponse(html.replace("__NONCE__", nonce).replace("__SCRIPT__", script), headers={
        "Content-Security-Policy": (
            f"default-src 'none'; script-src 'nonce-{nonce}'; style-src 'nonce-{nonce}'; "
            "connect-src 'self'; base-uri 'none'; form-action 'none'; frame-ancestors 'none'"
        ),
        "Referrer-Policy": "no-referrer",
        "Permissions-Policy": "camera=(), microphone=(), geolocation=()",
    })


@dataclass(frozen=True)
class Access:
    company: Company
    actor_id: int
    rights: set[str]

    @property
    def departments(self):
        return "employees.read" in self.rights

    def check(self, *permissions, departments=False):
        if not self.rights.issuperset(permissions) or departments and not self.departments:
            raise PermissionError


async def _snapshot(db: Session):
    # Must run before authentication issues the first SELECT. In particular,
    # do not mix the two reads of the catalogue and sales with a later ledger.
    await db.execute(text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ"))


async def _access(db, company_id, actor_id):
    company = await db.scalar(select(Company).join(user_companies,
        user_companies.c.company_id == Company.id).join(User, User.id == user_companies.c.user_id).where(
            Company.id == company_id, Company.is_active.is_(True), User.id == actor_id, User.is_active.is_(True)))
    if not company:
        raise PermissionError
    rights = set(await db.scalars(select(Permission.name).join(
        role_permissions, role_permissions.c.permission_id == Permission.id).join(
        UserCompanyRole, UserCompanyRole.role_id == role_permissions.c.role_id).where(
            UserCompanyRole.company_id == company_id, UserCompanyRole.user_id == actor_id,
            UserCompanyRole.is_active.is_(True))))
    access = Access(company, actor_id, rights)
    access.check("reports.read", "journal_entries.read")
    if company.chart_of_accounts_template != "general_291":
        raise ManagementError("Для звіту потрібен загальний план рахунків № 291.")
    return access


async def reader(company_id: Id, db: Session, _=Depends(_snapshot), user: User = Depends(get_current_user)):
    return await _access(db, company_id, user.id)


Viewer = Annotated[Access, Depends(reader)]


@router.get(prefix + "/status")
async def status(company_id: Id, db: Session, access: Viewer):
    units = await service.departments(db, company_id) if access.departments else {}
    centers = await service.directory(db, company_id, units)
    return dict(company_id=company_id, company_name=access.company.name, departments=list(units.values()),
                centers=list(centers.values()), reports=await service.history(db, company_id, access.departments),
                can_departments=access.departments, can_sales=_SALES <= access.rights,
                can_configure="companies.update" in access.rights, can_save="journal_entries.approve" in access.rights)


async def _write(db, access, data):
    center = isinstance(data, CenterInput)
    need = "companies.update" if center else "journal_entries.approve"
    linked = data.department_id is not None if center else data.report.include_departments
    access.check(need, departments=linked)
    company_id, actor_id = access.company.id, access.actor_id
    try:
        if center:
            row = await service.new_center(db, company_id, actor_id, data, access.departments)
        else:
            row = await service.save_report(db, access.company, actor_id, data, access.departments)
        await db.commit()
    except DBAPIError as error:
        if getattr(error.orig, "sqlstate", "") not in {"23505", "40001"}:
            raise
        # A concurrent identical request may have won after our snapshot.
        await db.rollback()
        await _snapshot(db)
        access = await _access(db, company_id, actor_id)
        access.check(need, departments=linked)
        row = await service.replay(db, ManagementCenter if center else ManagementReport, company_id, actor_id, data)
        if not row:
            raise
    if center:
        units = await service.departments(db, company_id) if access.departments else {}
        return service.center_view(row, units)
    return service.report_view(row)


@router.post(prefix + "/centers")
async def save_center(company_id: Id, db: Session, access: Viewer, data: CenterInput):
    return await _write(db, access, data)


@router.post(prefix + "/preview")
async def preview(company_id: Id, db: Session, access: Viewer, data: ReportInput):
    access.check(departments=data.include_departments)
    return await service.preview(db, access.company, data)


@router.post(prefix + "/sales")
async def sales(company_id: Id, db: Session, access: Viewer, data: Review):
    access.check(*_SALES, departments=data.report.include_departments)
    report = await service.reviewed(db, access.company, data)
    return await read_management_sales(db, company_id=company_id, lines=report["lines"])


@router.post(prefix + "/reports")
async def save_report(company_id: Id, db: Session, access: Viewer, data: SaveReport):
    return await _write(db, access, data)


@router.get(prefix + "/reports/{report_id}")
async def retrieve(company_id: Id, report_id: Id, db: Session, access: Viewer):
    statement = select(ManagementReport).where(
        ManagementReport.id == report_id, ManagementReport.company_id == company_id)
    if not access.departments:
        statement = statement.where(ManagementReport.include_departments.is_(False))
    row = await db.scalar(statement)
    if not row:
        raise HTTPException(404, "Звіт не знайдено.")
    return service.report_view(row)

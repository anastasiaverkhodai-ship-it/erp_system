"""Ukrainian workspace. Discover existing grants, never issue new ones here."""
import os
from pathlib import Path
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Response
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import get_current_user
from app.core.database import get_db
from app.models.company import Company
from app.models.permission import Permission
from app.models.rbac import role_permissions, user_roles
from app.models.role import Role
from app.models.user import User
from app.models.user_company import user_companies
from app.models.user_company_role import UserCompanyRole
from app.services.payroll_review_profiles import reserved_role


router = APIRouter(tags=["Робоче місце"])
DATA = Path(__file__).resolve().parents[2] / "data"
ASSETS = {
    "desk.css", "desk.js", "desk_views.js", "desk_trade.js", "desk_finance.js",
    "desk_home.js", "desk_ui.js", "desk_admin.js",
    "desk_cloud.js", "desk_network.css", "desk_network.js", "desk_team.css", "desk_team.js",
    "desk_opening.css", "desk_opening.js", "desk_copies.js", "desk_copies.css",
}
SECURITY = {
    "Cache-Control": "no-store",
    "Content-Security-Policy": (
        "default-src 'none'; script-src 'self'; style-src 'self'; connect-src 'self'; "
        "img-src 'self'; base-uri 'none'; form-action 'none'; frame-ancestors 'none'"
    ),
    "Referrer-Policy": "no-referrer",
    "X-Content-Type-Options": "nosniff",
    "X-Frame-Options": "DENY",
}
Session = Annotated[AsyncSession, Depends(get_db)]
Actor = Annotated[User, Depends(get_current_user)]


@router.get("/app", include_in_schema=False)
async def workspace():
    page = (DATA / "desk.html").read_bytes()
    space = os.getenv("ERP_DESKTOP_SPACE")
    label = {"office": "Моє підприємство", "demo": "Демоверсія"}.get(space)
    if space == "office" and os.getenv("ERP_TEAM_CLOUD") == "1":
        label = "Спільне підприємство"
        page = page.replace(b"<body>", b'<body data-team="enabled" data-cloud="enabled">', 1)
    elif space == "office":
        page = page.replace(b"<body>", b'<body data-team="enabled">', 1)
    if label:
        page = page.replace("Робоче місце".encode(), label.encode())
    return Response(page, media_type="text/html", headers=SECURITY)


@router.get("/app/assets/{name}", include_in_schema=False)
async def asset(name: str):
    if name not in ASSETS:
        raise HTTPException(404)
    media = "text/css" if name.endswith(".css") else "text/javascript"
    return Response((DATA / name).read_bytes(), media_type=media, headers=SECURITY)


@router.get("/api/v1/desk/access")
async def access(db: Session, user: Actor, response: Response):
    response.headers["Cache-Control"] = "no-store"
    can_create = await db.scalar(
        select(Permission.id).join(role_permissions).join(
            user_roles, user_roles.c.role_id == role_permissions.c.role_id
        ).where(user_roles.c.user_id == user.id, Permission.name == "companies.create").limit(1)
    )
    return {"can_create_company": can_create is not None}


@router.get("/api/v1/companies/{company_id}/desk")
async def rights(company_id: int, db: Session, user: Actor, response: Response):
    """Only this user's active roles and their permissions in an active linked company."""
    response.headers["Cache-Control"] = "no-store"
    if not 0 < company_id <= 2147483647:
        raise HTTPException(404)
    membership = user_companies.c
    result = (await db.execute(
        select(Company.id, Role.name, Permission.name)
        .select_from(Company)
        .join(user_companies, Company.id == membership.company_id)
        .outerjoin(UserCompanyRole, (UserCompanyRole.company_id == Company.id) &
                   (UserCompanyRole.user_id == membership.user_id) & UserCompanyRole.is_active.is_(True))
        .outerjoin(Role, Role.id == UserCompanyRole.role_id)
        .outerjoin(role_permissions, role_permissions.c.role_id == Role.id)
        .outerjoin(Permission, Permission.id == role_permissions.c.permission_id)
        .where(Company.id == company_id, Company.is_active.is_(True), membership.user_id == user.id)
    )).all()
    if not result:
        raise HTTPException(404, "Підприємство недоступне.")
    grants = {p for _, _, p in result if p}
    assignable = []
    office = os.getenv("ERP_DESKTOP_SPACE") == "office"
    local_admin = office and any(r == "admin" for _, r, _ in result)
    if not office and "users.create" in grants:
        # Offer only the standard company roles, never a global or a review profile.
        roles = await db.scalars(select(Role).where(Role.name.in_(
            ("admin", "director", "accountant", "manager", "seller", "hr_manager")
        )).order_by(Role.name))
        for role in roles:
            if not await reserved_role(db, role):
                assignable.append(role.name)
    return {
        **({"cloud": True} if office and os.getenv("ERP_TEAM_CLOUD") == "1" else {}),
        **({"office_copies": True} if local_admin and "companies.update" in grants else {}),
        **({"team_admin": True} if local_admin and "users.create" in grants else {}),
        "company_id": company_id,
        "roles": sorted({r for _, r, _ in result if r}),
        "permissions": sorted(grants),
        "assignable": assignable,
    }

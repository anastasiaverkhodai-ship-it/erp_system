"""Backup status and manual trigger for the local administrator only."""
from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.permissions import require_company_permission
from app.core.database import get_db
from app.models.company import Company
from app.models.role import Role
from app.models.user import User
from app.models.user_company import user_companies
from app.models.user_company_role import UserCompanyRole
from app.services.desktop_backup import desktop_office, single_office, request_backup


async def office_admin(company_id: int,
                       actor: User = Depends(require_company_permission("companies.update")),
                       db: AsyncSession = Depends(get_db)):
    if not desktop_office():
        raise HTTPException(404)
    member = user_companies.c
    permitted = await db.scalar(select(Role.id).select_from(Role)
        .join(UserCompanyRole, UserCompanyRole.role_id == Role.id)
        .join(Company, UserCompanyRole.company_id == Company.id)
        .join(user_companies, member.company_id == Company.id)
        .where(Company.id == company_id, Company.is_active.is_(True),
               member.user_id == actor.id, UserCompanyRole.user_id == actor.id,
               UserCompanyRole.is_active.is_(True), Role.name == "admin"))
    if not permitted:
        raise HTTPException(403)
    await single_office(db, company_id)


router = APIRouter(prefix="/companies/{company_id}/office-copies", dependencies=[Depends(office_admin)])


@router.get("")
async def status():
    return await request_backup("status")


@router.post("")
async def create():
    return await request_backup("manual")

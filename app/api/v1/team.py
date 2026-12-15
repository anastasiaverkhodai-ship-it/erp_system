"""Team management belongs to the company administrator. Enrollment requires an invitation."""
import os
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, HTTPException, Path
from fastapi.exceptions import RequestValidationError
from fastapi.routing import APIRoute
from pydantic import BaseModel, ConfigDict, EmailStr, Field, field_validator, model_validator
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.permissions import require_company_permission
from app.core.database import get_db
from app.models.user import User
from app.services import team
from app.team_access import office


class TeamRoute(APIRoute):
    def get_route_handler(self):
        handler = super().get_route_handler()

        async def safe(request):
            if not office():
                raise HTTPException(404)
            try:
                return await handler(request)
            except RequestValidationError:
                # The default validation response includes the submitted password and code.
                raise HTTPException(422, "Перевірте дані для доступу.") from None
        return safe


Role = Literal["director", "accountant", "manager", "seller"]
Id = Annotated[int, Path(ge=1, le=2147483647)]
Session = Annotated[AsyncSession, Depends(get_db)]


class Contact(BaseModel):
    model_config = ConfigDict(extra="forbid")
    email: EmailStr = Field(max_length=255)

    @field_validator("email")
    @classmethod
    def normalize(cls, value):
        value = value.casefold()
        if len(value) > 255:
            raise ValueError("email")
        return value


class Invitation(Contact):
    first_name: str = Field(max_length=100)
    last_name: str = Field(max_length=100)
    role: Role

    @field_validator("first_name", "last_name")
    @classmethod
    def name(cls, value):
        if not value.isprintable() or not value.strip():
            raise ValueError("name")
        return value.strip()


class Change(BaseModel):
    model_config = ConfigDict(extra="forbid")
    action: Literal["role", "block", "reissue"]
    role: Role | None = None

    @model_validator(mode="after")
    def check_action(self):
        if (self.action == "role") != (self.role is not None):
            raise ValueError("role")
        return self


class Activation(Contact):
    code: str = Field(max_length=128, repr=False)
    otp: str | None = Field(default=None, max_length=16, repr=False)
    otp_secret: str | None = Field(default=None, max_length=128, repr=False)
    password: str = Field(min_length=12, max_length=256, repr=False)
    confirmation: str = Field(min_length=12, max_length=256, repr=False)

    @model_validator(mode="after")
    def check_password(self):
        if self.password != self.confirmation or len(self.password.strip()) < 12:
            raise ValueError("password")
        return self


async def admin(company_id: Id, db: Session,
                user: Annotated[User, Depends(require_company_permission("users.create"))]):
    await team.check_admin(db, company_id, user.id)
    return user.id


Actor = Annotated[int, Depends(admin)]
router = APIRouter(route_class=TeamRoute, tags=["Доступ працівників"])


@router.get("/companies/{company_id}/team")
async def overview(company_id: Id, db: Session, actor: Actor):
    return await team.overview(db, company_id)


@router.post("/companies/{company_id}/team/invite")
async def invite(company_id: Id, data: Invitation, db: Session, actor: Actor):
    return await team.change(db, company_id, actor, "invite", **data.model_dump())


@router.post("/companies/{company_id}/team/{member_id}")
async def change(company_id: Id, member_id: Id, data: Change, db: Session, actor: Actor):
    return await team.change(db, company_id, actor, data.action, member_id=member_id, role=data.role)


@router.post("/team/activate")
async def activate(data: Activation, db: Session):
    await team.activate(db, data.email, data.code, data.password)
    if os.environ.get("ERP_TEAM_CLOUD") == "1":
        from app.cloud_auth import activate_otp
        await activate_otp(db, data.email, data.otp_secret, data.otp)
    await db.commit()
    return {"ok": True}

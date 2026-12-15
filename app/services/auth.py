import asyncio
import os

from fastapi import HTTPException, status
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.security import (
    create_access_token,
    create_refresh_token,
    hash_password,
    verify_password,
)
from app.models.user import User
from app.schemas.auth import LoginRequest, RegisterRequest


async def register_user(
    data: RegisterRequest,
    db: AsyncSession,
) -> User:

    result = await db.execute(
        select(User).where(User.email == data.email)
    )

    existing_user = result.scalar_one_or_none()

    if existing_user is not None:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="User with this email already exists",
        )

    user = User(
        email=data.email,
        password_hash=hash_password(data.password),
        first_name=data.first_name,
        last_name=data.last_name,
    )

    db.add(user)

    await db.commit()
    await db.refresh(user)

    return user


async def login_user(
    data: LoginRequest,
    db: AsyncSession,
) -> dict:

    from app.team_access import office
    if office():
        result = await db.execute(select(User).where(User.email == data.email.casefold()))
    else:
        result = await db.execute(select(User).where(User.email == data.email))

    user = result.scalar_one_or_none()

    if office() and (user is None or not user.is_active):
        # Match the password hashing cost and public response of a failed login.
        await asyncio.to_thread(hash_password, data.password)
        raise HTTPException(status_code=401)
    if user is None:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid email or password",
        )

    if not user.is_active:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="User account is inactive",
        )

    valid = (await asyncio.to_thread(verify_password, data.password, user.password_hash)
             if office() else verify_password(data.password, user.password_hash))
    if not valid:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid email or password",
        )

    if office():
        from app.services.team import team_session
        version = await team_session(db, user.id, user.password_hash)
        if version is None:
            raise HTTPException(status_code=401)
        if os.environ.get("ERP_TEAM_CLOUD") == "1":
            from app.cloud_auth import verify_otp
            await verify_otp(db, user, data.otp)
        token = create_access_token(user.id, team_version=version)
    else:
        token = create_access_token(user.id)
    return {
        "access_token": token,
        "refresh_token": create_refresh_token(user.id),
        "token_type": "bearer",
    }
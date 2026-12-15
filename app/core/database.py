from sqlalchemy.ext.asyncio import (
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)
from sqlalchemy.orm import DeclarativeBase

from app.core.config import PILOT, settings


engine = create_async_engine(
    settings.database_url,
    echo=not PILOT,
    **({"pool_pre_ping": True, "connect_args": {"server_settings": {"search_path": "public"}}} if PILOT else {}),
    hide_parameters=True,  # Never echo reviewer identities or payroll evidence.
)


AsyncSessionLocal = async_sessionmaker(
    bind=engine,
    class_=AsyncSession,
    expire_on_commit=False,
)


class Base(DeclarativeBase):
    pass


async def get_db():
    async with AsyncSessionLocal() as session:
        yield session
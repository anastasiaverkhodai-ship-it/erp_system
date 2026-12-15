"""Local-only command channel. Never expose the launcher connection or archive to a browser."""
import asyncio
import json
import os
from contextlib import suppress

from fastapi import HTTPException
from sqlalchemy import select
from app.models.company import Company


def desktop_office():
    return os.environ.get("ERP_DESKTOP_SPACE") == "office"


async def single_office(db, company_id):
    values = (await db.scalars(select(Company.id).limit(2))).all()
    if values != [company_id]:
        raise HTTPException(403, "Ця дія доступна для окремої бази одного підприємства.")


async def request_backup(action):
    if not desktop_office() or action not in ("status", "before", "after", "manual"):
        raise HTTPException(404)
    try:
        path, ticket = os.environ["ERP_BACKUP_SOCKET"], os.environ["ERP_BACKUP_TICKET"]
        async with asyncio.timeout(150):
            reader, writer = await asyncio.open_unix_connection(path, limit=4096)
            try:
                writer.write(f"{ticket} {action}\n".encode("ascii"))
                await writer.drain()
                state = json.loads(await reader.readline())
                if not state["ok"]:
                    raise ValueError
                return state
            finally:
                writer.close()
                with suppress(OSError):
                    await writer.wait_closed()
    except (OSError, KeyError, TypeError, ValueError, TimeoutError):
        raise HTTPException(503, "Не вдалося перевірити резервну копію.") from None


async def before_opening(db, company_id):
    if desktop_office():
        await single_office(db, company_id)
        await request_backup("before")


async def after_opening():
    if desktop_office():
        # This is after commit. Never report that the posting failed if its second backup fails.
        with suppress(HTTPException):
            await request_backup("after")

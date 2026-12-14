"""Authenticated internal file exchange. Nothing here contacts external services."""
import json
import os

from starlette.concurrency import run_in_threadpool
from fastapi import APIRouter
from fastapi.responses import HTMLResponse, Response
from sqlalchemy.exc import DBAPIError

from app.api.v1.management import Id, ManagementRoute, Session, Viewer, _access, _snapshot, internal_panel
from app.schemas.exchange import FileRequest, Retry, Send, Verification
from app.services import exchange
from app.services.exchange_data import _pairs
from app.services.exchange_documents import challenge, decode, valid
from app.services.exchange_dps import Handoff, build_handoff
from app.services.exchange_transport import config
from app.services.management_analysis import ManagementError


class ExchangeRoute(ManagementRoute):
    invalid_input = "Перевірте файл, вид обміну та номер джерела."
    unavailable = "Обмін тимчасово недоступний."


router = APIRouter(tags=["Обмін"], route_class=ExchangeRoute)
prefix = "/companies/{company_id}/exchange"


@router.get("/exchange/panel", response_class=HTMLResponse)
async def panel():
    return internal_panel("exchange")


@router.get(prefix + "/status")
async def status(company_id: Id, db: Session, access: Viewer):
    return await exchange.status(db, access)


@router.get(prefix + "/files/{file_id}/download")
async def download(company_id: Id, file_id: Id, db: Session, access: Viewer):
    row = await exchange.original(db, access, file_id, content=True)
    return Response(content=row.content, media_type="application/zip" if row.kind == "tax" else "application/json",
        headers={"Content-Disposition": f'attachment; filename="{row.filename}"',
                 "X-ERP-SHA256":row.sha256, "X-ERP-Filing-Status":"BLOCKED"})


@router.get(prefix + "/files/{file_id}/challenge")
async def signing_bytes(company_id: Id, file_id: Id, db: Session, access: Viewer):
    row = await exchange.original(db, access, file_id)
    return Response(content=challenge(row), media_type="application/json",
        headers={"Content-Disposition": f'attachment; filename="exchange-{file_id}-challenge.json"'})


async def _write(db, access, req, operation, **kwargs):
    cid, actor = access.company.id, access.actor_id
    try:
        result = await operation(db, access, req, **kwargs)
        await db.commit()
        return result
    except DBAPIError as err:
        await db.rollback()
        if getattr(err.orig, "sqlstate", "") in {"23505", "40001", "40P01"}:
            await _snapshot(db)
            fresh = await _access(db, cid, actor)
            if await exchange.replay(db, fresh, req, exchange.File if isinstance(req, FileRequest) else exchange.Event):
                return await operation(db, fresh, req, **kwargs)
            raise ManagementError("Запис уже існує або змінився. Перевірте журнал.") from None
        if getattr(err.orig, "sqlstate", "") in {"22001", "22003","22007","22008","23502"}:
            raise ManagementError("Перевірте довжину полів, дати й діапазон сум.") from None
        raise
    except Exception:
        await db.rollback()
        raise


@router.post(prefix + "/files")
async def files(company_id: Id, db: Session, access: Viewer, data: FileRequest):
    return await _write(db, access, data, exchange.create)


@router.post(prefix + "/verify")
async def verify(company_id: Id, db: Session, access: Viewer, data: Verification):
    return await _write(db, access, data, exchange.check_signature)


@router.post(prefix + "/send")
async def send(company_id: Id, db: Session, access: Viewer, data: Send):
    return await _write(db, access, data, exchange.enqueue)


@router.post(prefix + "/retry")
async def retry(company_id: Id, db: Session, access: Viewer, data: Retry):
    return await _write(db, access, data, exchange.enqueue, retry=True)


@router.post(prefix + "/files/{file_id}/dps/export")
async def dps_export(company_id: Id, file_id: Id, db: Session, access: Viewer, data: Handoff):
    access.check("companies.update","journal_entries.approve")
    row = await exchange.original(db, access, file_id, content=True)
    valid(row.kind == "tax" and row.flow == "import", "Виберіть пакет податку на прибуток.")
    try:
        roster = json.loads(os.environ.get("ERP_DPS_ATTESTATION_KEYS","{}"), object_pairs_hook=_pairs)
        public = decode(roster[str(company_id)][data.key_id], 32)
        valid(public not in [v["public"] for v in config(company_id)[0].values()])
    except (ValueError, KeyError, TypeError, RecursionError):
        raise ManagementError("Потрібен окремий довірений ключ провайдера звітності.") from None
    payload = await run_in_threadpool(build_handoff, row.content, access.company.edrpou, data, public)
    return Response(content=json.dumps(payload, separators=(",",":")), media_type="application/json",
        headers={"Content-Disposition":f'attachment; filename="dps-transport-{file_id}.json"',
                 "X-ERP-Filing-Status":"BLOCKED"})

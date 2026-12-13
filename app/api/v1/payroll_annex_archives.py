"""Internal-only annex archives. Every operation uses the company in the path."""
import json
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Path, Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.routing import APIRoute
from sqlalchemy import select
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.permissions import require_company_permission
from app.core.database import get_db
from app.models.company import Company
from app.models.user import User
from app.schemas.payroll_annex_archive import (
    NativePreview, NativeReplay, NativeSave, NativeScope, PersonnelCheck, Preview, Replay, SaveArchive,
)
from app.services import payroll_annex_native as native
from app.services import payroll_annex_retention as storage
from app.services.payroll_annex_header_check import HeaderCheck, compare_header
from app.services.payroll_annex_history import HistoryPreview, HistoryReplay, compare_history
from app.services.payroll_annex_movement_archive import (
    MovementPreview, MovementReplay, preview_movement, reconcile_movement,
)
from app.services.payroll_annex_personnel_check import compare_personnel
from app.services.payroll_regulatory_draft_archive import create_draft_archive


def _unique(items):
    result = dict(items)
    if len(result) != len(items):
        raise ValueError("Duplicate JSON keys")
    return result


class ConfidentialRoute(APIRoute):
    def get_route_handler(self):
        handle = super().get_route_handler()

        async def route(request: Request):
            if request.method == "POST":
                size = request.headers.get("content-length", "")
                if not size.isascii() or not size.isdecimal() or len(size) > 10:
                    raise HTTPException(411, "Content length required")
                if int(size) > 32 * 1024 * 1024:
                    raise HTTPException(413, "Annex input too large")
                if request.headers.get("content-type", "").split(";")[0].strip().lower() != "application/json":
                    raise HTTPException(415, "JSON required")
                content = await request.body()
                try:
                    if len(content) != int(size):
                        raise ValueError()
                    json.loads(content.decode("utf-8"), object_pairs_hook=_unique)
                except (ValueError, RecursionError):
                    raise HTTPException(422, "Invalid JSON input") from None
            try:
                response = await handle(request)
            except RequestValidationError:
                raise HTTPException(422, "Invalid annex or evidence fields") from None
            except storage.ArchiveMissing:
                raise HTTPException(404, "Annex not found") from None
            except (ValueError, ArithmeticError, OverflowError):
                raise HTTPException(409, "Annex sources, scope or integrity checks failed") from None
            except DBAPIError as exc:
                state = getattr(exc.orig, "sqlstate", "")
                if state == "42501":
                    raise HTTPException(403, "Archive access denied") from None
                if state in {"23505", "23503", "23514", "40001", "40P01"}:
                    raise HTTPException(409, "Conflicting archive or source revision") from None
                raise HTTPException(500, "Internal archive unavailable") from None
            response.headers["Cache-Control"] = "no-store"
            response.headers["X-ERP-Filing-Status"] = "BLOCKED"
            response.headers["X-Content-Type-Options"] = "nosniff"
            return response
        return route


router = APIRouter(
    prefix="/companies/{company_id}/payroll-regulatory-reports/{report_id}/annex-archive",
    tags=["Внутрішні архіви Д1, Д5, Д6"], route_class=ConfidentialRoute,
)
Identifier = Annotated[int, Path(gt=0, le=2147483647)]
Session = Annotated[AsyncSession, Depends(get_db)]


def company_access(permission):
    async def authorize(company_id: Identifier, db: Session,
                        user: User = Depends(require_company_permission(permission))):
        active = await db.scalar(select(Company.id).where(
            Company.id == company_id, Company.is_active.is_(True)))
        if not active:
            raise HTTPException(403, "Inactive or inaccessible company")
        return user
    return authorize


Writer = Annotated[User, Depends(company_access("employees.manage"))]
Reader = Annotated[User, Depends(company_access("employees.read"))]


def _summary(content, fingerprint):
    packet = json.loads(content)
    preview = packet["preview"]
    return dict(archive_sha256=fingerprint, xml_sha256=preview["document_sha256"],
                draft_scope=preview["draft_scope"], document_type=packet["document_type"],
                row_count=preview["row_count"], official_generation="BLOCKED",
                statutory_mapping_approved=False, regulator_accepted=False,
                unresolved_dependencies=preview["unresolved_dependencies"])


def _metadata(row):
    return dict(_summary(row.content, row.archive_sha256), id=row.id, created_at=row.created_at)


@router.post("/preview")
async def preview(company_id: Identifier, report_id: Identifier, data: Preview, db: Session, actor: Writer):
    await storage.require_empty_draft(db, company_id=company_id, report_id=report_id)
    draft = await create_draft_archive(db, company_id=company_id, report_id=report_id,
                                       **data.sources.inputs())
    return _summary(draft.content, draft.archive_sha256)


@router.post("", status_code=201)
async def save(company_id: Identifier, report_id: Identifier, data: SaveArchive, db: Session, actor: Writer):
    try:
        row = await storage.retain(db, company_id=company_id, report_id=report_id, actor_id=actor.id,
                                   request_key=data.request_key, expected_archive_sha256=data.expected_archive_sha256,
                                   **data.sources.inputs())
        result = _metadata(row)
        await db.commit()
        return result
    except Exception:
        await db.rollback()
        raise


@router.get("")
async def metadata(company_id: Identifier, report_id: Identifier, db: Session, actor: Reader):
    return _metadata(await storage.load(db, company_id=company_id, report_id=report_id))


def _download(verified, *, xml=False):
    row, packet, document = verified
    scope = packet["preview"]["draft_scope"]
    suffix = "xml" if xml else "json"
    filename = f"INTERNAL_{scope['kind'].upper()}_{scope['reporting_month']}_{row.id}.{suffix}"
    return Response(content=document if xml else bytes(row.content),
                    media_type="application/xml" if xml else "application/json",
                    headers={"Content-Disposition": f'attachment; filename="{filename}"',
                             "X-ERP-Archive-SHA256": row.archive_sha256, "X-ERP-XML-SHA256": row.xml_sha256})


@router.get("/internal.xml", response_class=Response)
async def xml_document(company_id: Identifier, report_id: Identifier, db: Session, actor: Reader):
    return _download(await storage.load_verified(db, company_id=company_id, report_id=report_id), xml=True)


@router.get("/packet", response_class=Response)
async def packet(company_id: Identifier, report_id: Identifier, db: Session, actor: Reader):
    return _download(await storage.load_verified(db, company_id=company_id, report_id=report_id))


@router.post("/reconcile")
async def reconcile(company_id: Identifier, report_id: Identifier, data: Replay, db: Session, actor: Writer):
    row, matched = await storage.reconcile_by_report(
        db, company_id=company_id, report_id=report_id,
        trusted_sha256=data.trusted_sha256, **data.sources.inputs())
    return dict(_metadata(row), matched=matched)


@router.post("/movement/preview")
async def movement_preview(company_id: Identifier, report_id: Identifier, data: MovementPreview,
                           db: Session, actor: Writer):
    return await preview_movement(db, company_id=company_id, report_id=report_id, data=data)


@router.post("/movement/reconcile")
async def movement_replay(company_id: Identifier, report_id: Identifier, data: MovementReplay,
                          db: Session, actor: Writer):
    return await reconcile_movement(db, company_id=company_id, report_id=report_id, data=data)


@router.post("/header-check")
async def header_check(company_id: Identifier, report_id: Identifier, data: HeaderCheck,
                       db: Session, actor: Writer):
    return await compare_header(db, company_id=company_id, report_id=report_id, data=data)


@router.post("/personnel")
async def personnel(company_id: Identifier, report_id: Identifier,
                    data: PersonnelCheck, db: Session, actor: Writer):
    return await compare_personnel(db, company_id=company_id, source_report_id=report_id,
                                   **data.model_dump())


@router.post("/native/capture")
async def native_capture(company_id: Identifier, report_id: Identifier, data: NativeScope,
                         db: Session, actor: Writer):
    try:
        result = await native.capture(db, company_id=company_id, report_id=report_id, data=data)
        await db.commit()
        return result
    except Exception:
        await db.rollback()
        raise


@router.post("/native/requirements")
async def native_requirements(company_id: Identifier, report_id: Identifier, data: NativeScope,
                              db: Session, actor: Writer):
    return await native.requirements(db, company_id=company_id, report_id=report_id, data=data)


@router.post("/native/preview")
async def native_preview(company_id: Identifier, report_id: Identifier, data: NativePreview,
                         db: Session, actor: Writer):
    draft, checks = await native.preview(db, company_id=company_id, report_id=report_id, data=data)
    return dict(_summary(draft.content, draft.archive_sha256), **checks)


@router.post("/native/save", status_code=201)
async def native_save(company_id: Identifier, report_id: Identifier, data: NativeSave,
                      db: Session, actor: Writer):
    try:
        row, checks = await native.save(db, company_id=company_id, report_id=report_id,
                                        actor_id=actor.id, data=data)
        result = dict(_metadata(row), **checks)
        await db.commit()
        return result
    except Exception:
        await db.rollback()
        raise


@router.post("/native/reconcile")
async def native_reconcile(company_id: Identifier, report_id: Identifier, data: NativeReplay,
                           db: Session, actor: Writer):
    row, checks = await native.replay(db, company_id=company_id, report_id=report_id, data=data)
    return dict(_metadata(row), **checks)


@router.post("/history/preview")
async def history_preview(company_id: Identifier, report_id: Identifier, data: HistoryPreview,
                          db: Session, actor: Writer):
    return await compare_history(db, company_id=company_id, report_id=report_id, data=data)


@router.post("/history/reconcile")
async def history_reconcile(company_id: Identifier, report_id: Identifier, data: HistoryReplay,
                            db: Session, actor: Writer):
    return await compare_history(db, company_id=company_id, report_id=report_id, data=data)

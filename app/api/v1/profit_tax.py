"""Company-scoped profit tax estimates. This router has no submission endpoint."""
from hashlib import sha256
import json
from pathlib import Path
import secrets
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Path as Param, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import HTMLResponse, Response
from starlette.concurrency import run_in_threadpool
from fastapi.routing import APIRoute
from sqlalchemy import select
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.permissions import require_company_permission
from app.core.database import get_db
from app.models.company import Company
from app.models.profit_tax import ProfitTaxDraft
from app.models.user import User
from app.models.user_company import user_companies
from app.schemas.profit_tax import AssetReview, Calculate, PostAccrual, ProfileCreate, SaveDraft
from app.schemas.profit_tax_xml import XmlExport
from app.services import profit_tax_service as tax
from app.services.profit_tax_xml import build_package
from app.services.profit_tax_posting import post_accrual, posting_state
from app.services.profit_tax_rules import ProfitTaxRuleError, period_for


def _unique(items):
    result = dict(items)
    if len(result) != len(items):
        raise ValueError()
    return result


class TaxRoute(APIRoute):
    def get_route_handler(self):
        handle = super().get_route_handler()

        async def route(request: Request):
            if request.method == "POST":
                if request.headers.get("content-type", "").split(";")[0].strip().lower() != "application/json":
                    raise HTTPException(415, "Потрібні дані у форматі JSON.")
                size = request.headers.get("content-length", "")
                if not size.isascii() or not size.isdecimal() or len(size) > 10 or int(size) > 524288:
                    raise HTTPException(413, "Перевірте розмір запиту.")
                raw = await request.body()
                try:
                    if int(size) != len(raw):
                        raise ValueError()
                    json.loads(raw.decode("utf-8"), object_pairs_hook=_unique)
                except (ValueError, RecursionError):
                    raise HTTPException(422, "Перевірте формат і повтори полів.") from None
            try:
                response = await handle(request)
            except RequestValidationError as exc:
                fields = [str(error["loc"][-1]) for error in exc.errors() if error["loc"]]
                names = [name for name in fields if name in (
                    "assets", "grant_limit", "source", "prior_income", "period_end", "adjustments", "amount", "line",
                    "differences_checked", "waiver_source", "reason", "tax_group", "asset_id")]
                suffix = " (" + ", ".join(sorted(set(names))) + ")" if names else ""
                raise HTTPException(422, "Перевірте параметри розрахунку" + suffix + ".") from None
            except (tax.TaxConflict, ProfitTaxRuleError) as exc:
                raise HTTPException(409, str(exc)) from None
            except (ValueError, ArithmeticError):
                raise HTTPException(409, "Перевірте період, режим, суми та підтвердні дані.") from None
            except DBAPIError as exc:
                state = getattr(exc.orig, "sqlstate", "")
                if state == "42501":
                    raise HTTPException(403, "Недостатньо прав для операції.") from None
                if state in {"23505", "23503", "23514", "40001", "40P01"}:
                    raise HTTPException(409, "Дані змінилися або суперечать збереженим записам.") from None
                raise HTTPException(500, "Податковий облік тимчасово недоступний.") from None
            response.headers["Cache-Control"] = "no-store"
            response.headers["X-Content-Type-Options"] = "nosniff"
            response.headers["X-ERP-Filing-Status"] = "BLOCKED"
            return response
        return route


router = APIRouter(tags=["Податок на прибуток"], route_class=TaxRoute)
prefix = "/companies/{company_id}/profit-tax"
CompanyId = Annotated[int, Param(gt=0, le=2147483647)]
Session = Annotated[AsyncSession, Depends(get_db)]


@router.get("/profit-tax/panel", response_class=HTMLResponse)
async def panel():
    assets = Path(__file__).resolve().parents[2] / "data"
    nonce = secrets.token_urlsafe(24)
    html = (assets / "profit_tax.html").read_text(encoding="utf-8")
    script = (assets / "profit_tax.js").read_text(encoding="utf-8")
    return HTMLResponse(html.replace("__NONCE__", nonce).replace("__SCRIPT__", script), headers={
        "Content-Security-Policy": (
            f"default-src 'none'; script-src 'nonce-{nonce}'; style-src 'nonce-{nonce}'; "
            "connect-src 'self'; base-uri 'none'; form-action 'none'; frame-ancestors 'none'"
        ),
        "Referrer-Policy": "no-referrer",
        "Permissions-Policy": "camera=(), microphone=(), geolocation=()",
    })


async def reader(company_id: CompanyId, db: Session,
                 actor: User = Depends(require_company_permission("journal_entries.read"))):
    linked = await db.scalar(select(Company.id).join(user_companies,
        user_companies.c.company_id == Company.id).where(
            Company.id == company_id, user_companies.c.user_id == actor.id, Company.is_active.is_(True)))
    if not linked:
        raise HTTPException(403, "Немає доступу до підприємства.")
    return actor


Reader = Annotated[User, Depends(reader)]


async def _has(db, company_id, actor, permission):
    try:
        await require_company_permission(permission)(company_id, current_user=actor, db=db)
    except HTTPException as error:
        if error.status_code != 403:
            raise
        return False
    return True


@router.get(prefix + "/status")
async def status(company_id: CompanyId, db: Session, actor: Reader):
    await tax.active_company(db, company_id)
    profile = await tax.latest_profile(db, company_id)
    drafts = (await db.execute(select(
        ProfitTaxDraft.id, ProfitTaxDraft.profile_id, ProfitTaxDraft.period_end,
        ProfitTaxDraft.revision, ProfitTaxDraft.digest, ProfitTaxDraft.created_at,
    ).where(ProfitTaxDraft.company_id == company_id)
        .order_by(ProfitTaxDraft.period_end.desc(), ProfitTaxDraft.revision.desc()))).mappings().all()
    return dict(profile=tax.profile_view(profile), drafts=drafts,
                can_configure=await _has(db, company_id, actor, "companies.update"),
                can_save=await _has(db, company_id, actor, "journal_entries.approve"),
                official_generation="BLOCKED")


@router.post(prefix + "/profiles", dependencies=[Depends(require_company_permission("companies.update"))])
async def configure(company_id: CompanyId, db: Session, actor: Reader, data: ProfileCreate):
    row = await tax.configure(db, company_id, actor.id, data)
    result = tax.profile_view(row)
    await db.commit()
    return result


@router.post(prefix + "/preview")
async def preview(company_id: CompanyId, db: Session, actor: Reader, data: Calculate):
    return await tax.preview(db, company_id, data)


@router.post(prefix + "/drafts", dependencies=[Depends(require_company_permission("journal_entries.approve"))])
async def save(company_id: CompanyId, db: Session, actor: Reader, data: SaveDraft):
    result = tax.draft_view(await tax.save_draft(db, company_id, actor.id, data))
    await db.commit()
    return result


@router.get(prefix + "/drafts/{draft_id}")
async def retrieve(company_id: CompanyId, draft_id: CompanyId, db: Session, actor: Reader):
    draft = await db.scalar(select(ProfitTaxDraft).where(
        ProfitTaxDraft.company_id == company_id, ProfitTaxDraft.id == draft_id))
    if not draft:
        raise HTTPException(404, "Чернетку не знайдено.")
    return tax.draft_view(draft)


@router.post(prefix + "/depreciation")
async def depreciation(company_id: CompanyId, db: Session, actor: Reader, data: AssetReview):
    from app.services.profit_tax_depreciation import read_tax_depreciation
    await tax.active_company(db, company_id)
    profile = await tax.require_profile(db, company_id, data.profile_id)
    period_for(end=data.end, prior_income=profile.prior_income)
    return await read_tax_depreciation(db, company_id=company_id, **data.model_dump(exclude={"profile_id"}))


@router.get(prefix + "/drafts/{draft_id}/reconciliation")
async def reconcile(company_id: CompanyId, draft_id: CompanyId, db: Session, actor: Reader):
    draft = await _load(db, company_id, draft_id)
    balance = await tax.reconcile(db, company_id, draft_id)
    create = (await _has(db, company_id, actor, "journal_entries.create")
              and await _has(db, company_id, actor, "journal_entries.approve"))
    reverse = await _has(db, company_id, actor, "journal_entries.reverse")
    return await posting_state(db, draft, balance, can_create=create, can_reverse=reverse)


async def _load(db, company_id, draft_id):
    row = await db.scalar(select(ProfitTaxDraft).where(
        ProfitTaxDraft.company_id == company_id, ProfitTaxDraft.id == draft_id))
    if not row:
        raise HTTPException(404, "Чернетку не знайдено.")
    return row


@router.get(prefix + "/drafts/{draft_id}/report")
async def report(company_id: CompanyId, draft_id: CompanyId, db: Session, actor: Reader):
    return await tax.verified_report(db, await _load(db, company_id, draft_id))


@router.post(prefix + "/drafts/{draft_id}/post", dependencies=[
    Depends(require_company_permission("journal_entries.create")),
    Depends(require_company_permission("journal_entries.approve")),
])
async def accrue(company_id: CompanyId, draft_id: CompanyId, db: Session, actor: Reader, data: PostAccrual):
    draft = await _load(db, company_id, draft_id)
    reverse = await _has(db, company_id, actor, "journal_entries.reverse")
    try:
        result = await post_accrual(db, draft, actor.id, data, can_reverse=reverse)
    except PermissionError:
        raise HTTPException(403, "Потрібне право сторнувати попереднє нарахування.") from None
    await db.commit()
    return result


@router.post(prefix + "/drafts/{draft_id}/xml", dependencies=[Depends(require_company_permission("journal_entries.approve"))])
async def export_xml(company_id: CompanyId, draft_id: CompanyId, db: Session, actor: Reader, data: XmlExport):
    draft = await _load(db, company_id, draft_id)
    current = await tax.verified_report(db, draft)
    company = await tax.active_company(db, company_id)
    accepted = None
    if data.accepted_draft_id:
        prior = await db.scalar(select(ProfitTaxDraft).where(
            ProfitTaxDraft.company_id == company_id, ProfitTaxDraft.id == data.accepted_draft_id,
            ProfitTaxDraft.period_end == draft.period_end, ProfitTaxDraft.revision < draft.revision))
        if not prior:
            raise ProfitTaxRuleError("Перевірте базу виправлення за обраний період.")
        accepted = tax.draft_view(prior)
    package, version = await run_in_threadpool(
        build_package, current, data, edrpou=company.edrpou, accepted=accepted,
        frequency=draft.payload["profile"]["frequency"], waiver=draft.payload["input"].get("waiver_source"))
    filename = f"profit-tax-{draft.period_end:%Y-%m}-{draft_id}.zip"
    return Response(content=package, media_type="application/zip", headers={
        "Content-Disposition": f'attachment; filename="{filename}"',
        "X-ERP-XML-Validation": "PASS", "X-ERP-Package-SHA256": sha256(package).hexdigest(),
        "X-ERP-Schema-Version": version,
    })

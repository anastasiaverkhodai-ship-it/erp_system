"""Company-scoped internal XML workflow. The shell contains no account data."""
from pathlib import Path
import secrets
from typing import Annotated, Literal

from fastapi import APIRouter, Query
from fastapi.responses import HTMLResponse
from sqlalchemy import select

from app.api.v1.payroll_annex_archives import ConfidentialRoute, Identifier, Session, Writer
from app.models.payroll import PayrollPeriod
from app.models.payroll_annex_archive import PayrollAnnexArchive as Archive
from app.models.payroll_regulatory_report import (
    PayrollRegulatoryReport as Report, PayrollRegulatoryReportRow as Row,
    payroll_hr_review_snapshots as hr,
)
from app.services.payroll_annex_retention import ArchiveMissing
from app.services.payroll_annex_month_review import MonthReview, review_month
from app.services.payroll_regulatory_artifact_source import require_period


router = APIRouter(
    prefix="/companies/{company_id}/payroll-annexes",
    tags=["Внутрішні документи Д1, Д5, Д6"], route_class=ConfidentialRoute,
)


@router.get("/panel", response_class=HTMLResponse)
async def panel(company_id: Identifier):
    assets = Path(__file__).resolve().parents[2] / "data"
    nonce = secrets.token_urlsafe(24)
    html = (assets / "payroll_annex_panel.html").read_text(encoding="utf-8")
    script = (assets / "payroll_annex_panel.js").read_text(encoding="utf-8")
    return HTMLResponse(html.replace("__NONCE__", nonce).replace("__SCRIPT__", script), headers={
        "Content-Security-Policy": (
            f"default-src 'none'; script-src 'nonce-{nonce}'; style-src 'nonce-{nonce}'; "
            "connect-src 'self'; base-uri 'none'; form-action 'none'; frame-ancestors 'none'"
        ),
        "Referrer-Policy": "no-referrer",
    })


@router.post("/month-review")
async def month_review(company_id: Identifier, data: MonthReview, db: Session, actor: Writer):
    return await review_month(db, company_id=company_id, data=data)


@router.get("/drafts")
async def drafts(company_id: Identifier, kind: Literal["d1", "d5", "d6"],
                 month: Annotated[str, Query(pattern=r"^[0-9]{4}-(0[1-9]|1[0-2])$")],
                 db: Session, actor: Writer):
    year, number = map(int, month.split("-"))
    periods = (await db.execute(select(
        PayrollPeriod.id, PayrollPeriod.year, PayrollPeriod.month, PayrollPeriod.status,
        PayrollPeriod.start_date, PayrollPeriod.end_date,
    ).where(PayrollPeriod.company_id == company_id, PayrollPeriod.year == year,
            PayrollPeriod.month == number, PayrollPeriod.status == "finalized").limit(2))).all()
    if not periods:
        raise ArchiveMissing()
    if len(periods) != 1:
        raise ValueError("Ambiguous period")
    period, = periods
    require_period(period)
    contains_rows = select(Row.id).where(
        Row.company_id == company_id, Row.payroll_regulatory_report_id == Report.id).exists()
    source = contains_rows if kind == "d1" else select(hr.c.id).where(
        hr.c.company_id == company_id, hr.c.payroll_period_id == period.id,
        hr.c.report_kind == kind, hr.c.report_revision == Report.revision,
        hr.c.payroll_regulatory_report_id == Report.id).exists()
    archived = select(Archive.id).where(
        Archive.company_id == company_id, Archive.report_id == Report.id).exists()
    query = select(Report.id, Report.revision, source.label("has_source"),
                   contains_rows.label("has_rows"), archived.label("archived")).where(
        Report.company_id == company_id, Report.payroll_period_id == period.id,
        Report.report_kind == kind, Report.status == "draft",
        Report.generated_at.is_(None), Report.generated_by.is_(None),
    ).order_by(Report.revision.desc())
    result = (await db.execute(query)).mappings().all()
    return dict(company_id=company_id, period_id=period.id, month=month, kind=kind,
                drafts=[dict(row) for row in result], official_generation="BLOCKED")

"""Read-only inventory and live source checks for a stored payroll month.

Each form is independent. A missing archive is not a determination that the
annex is required. No taxpayer identity or compensation leaves this service.
"""
from collections import defaultdict
from decimal import Decimal
import xml.etree.ElementTree as ET

from pydantic import Field
from sqlalchemy import select

from app.models.company import Company
from app.models.payroll import PayrollPeriod
from app.models.payroll_annex_archive import PayrollAnnexArchive as Archive
from app.models.payroll_regulatory_artifact import PayrollRegulatoryArtifact as Artifact
from app.models.payroll_regulatory_report import (
    PayrollRegulatoryReport as Report, PayrollRegulatoryReportRow as Row, payroll_hr_review_snapshots as hr,
)
from app.schemas.payroll_annex_archive import NativeScope, Positive, StrictInput
from app.schemas.payroll_regulatory_artifact import RegulatoryArtifactCreate
from app.services.payroll_annex_native import _collect
from app.services.payroll_annex_personnel_check import _compare_rows
from app.services.payroll_annex_retention import ArchiveMissing, load_verified
from app.services.payroll_regulatory_artifact_service import read_regulatory_artifact
from app.services.payroll_regulatory_artifact_source import capture_regulatory_artifact_source, require_period
from app.services.payroll_regulatory_d1_completeness import money
from app.services.payroll_tax_policy_correction_source import source_hash


class MonthReview(StrictInput):
    month: str = Field(pattern=r"^[0-9]{4}-(0[1-9]|1[0-2])$")
    d1_report_id: Positive | None = None
    d1_source_id: Positive | None = None
    d1_correction_id: Positive | None = None
    d5_report_id: Positive | None = None
    d5_source_id: Positive | None = None
    d6_report_id: Positive | None = None
    d6_source_id: Positive | None = None


def _check(ok):
    if not ok:
        raise ValueError("Inconsistent payroll review scope or evidence")


async def _period(db, company_id, month):
    year, number = map(int, month.split("-"))
    periods = (await db.execute(select(
        PayrollPeriod.id, PayrollPeriod.year, PayrollPeriod.month, PayrollPeriod.status,
        PayrollPeriod.start_date, PayrollPeriod.end_date, Company.edrpou, Company.name,
    ).select_from(PayrollPeriod).join(Company, Company.id == PayrollPeriod.company_id).where(
        Company.id == company_id, Company.is_active.is_(True), PayrollPeriod.year == year,
        PayrollPeriod.month == number, PayrollPeriod.status == "finalized").limit(2))).all()
    if not periods:
        raise ArchiveMissing()
    _check(len(periods) == 1)
    require_period(periods[0])
    return periods[0]


async def _inventory(db, company_id, period_id):
    salary = select(Row.id).where(Row.company_id == company_id,
                                  Row.payroll_regulatory_report_id == Report.id).exists()
    personnel = select(hr.c.id).where(hr.c.company_id == company_id, hr.c.payroll_period_id == period_id,
        hr.c.report_kind == Report.report_kind, hr.c.report_revision == Report.revision,
        hr.c.payroll_regulatory_report_id == Report.id).exists()
    retained = select(Archive.id).where(Archive.company_id == company_id,
                                        Archive.report_id == Report.id).exists()
    drafts = (await db.execute(select(Report.id, Report.report_kind, Report.revision,
        salary.label("salary"), personnel.label("personnel"), retained.label("retained")).where(
        Report.company_id == company_id, Report.payroll_period_id == period_id, Report.status == "draft",
        Report.generated_at.is_(None), Report.generated_by.is_(None),
        Report.report_kind.in_(("d1", "d5", "d6"))).order_by(Report.id))).all()
    latest = (await db.execute(select(Artifact.id, Artifact.report_id, Artifact.version).where(
        Artifact.company_id == company_id, Artifact.payroll_period_id == period_id,
        Artifact.report_kind == "4df").order_by(Artifact.version.desc()).limit(1))).first()
    return drafts, latest


def _choose(options, selected):
    if selected is not None:
        _check(selected in options)
        return selected
    return options[0] if len(options) == 1 else None


async def _annex(db, company_id, period, kind, drafts, data):
    own = [r for r in drafts if r.report_kind == kind]
    archives = [r.id for r in own if r.retained]
    sources = [r.id for r in own if not r.retained and (r.salary if kind == "d1" else r.personnel)]
    rid = _choose(archives, getattr(data, kind + "_report_id"))
    sid = _choose(sources, getattr(data, kind + "_source_id"))
    correction = data.d1_correction_id if kind == "d1" else None
    if correction:
        _check(rid is not None and sid is not None)
    section = dict(report_id=rid, source_id=sid, archive_choices=archives, source_choices=sources,
                   status="CHOOSE_ARCHIVE" if archives else "NO_ARCHIVE")
    if not rid:
        return section, None

    archived, packet, xml = await load_verified(db, company_id=company_id, report_id=rid)
    preview = packet["preview"]
    scope = preview["draft_scope"]
    revision = next(r.revision for r in own if r.id == rid)
    _check(scope == dict(company_id=company_id, report_id=rid, period_id=period.id, kind=kind,
                         reporting_month=data.month, revision=revision))
    section.update(archive_sha256=archived.archive_sha256, xml_sha256=archived.xml_sha256,
                   document_type=packet["document_type"], row_count=preview["row_count"])
    body = ET.fromstring(xml).find("DECLARBODY")
    if body.findtext("HTIN") != period.edrpou or body.findtext("HNAME") != period.name:
        return dict(section, status="COMPANY_CHANGED"), None
    if packet["document_type"] != "original":
        return dict(section, status="CORRECTION_ARCHIVE"), None
    if not sid:
        return dict(section, status="CHOOSE_SOURCE" if sources else "NO_SOURCE"), body
    try:
        witness, rows = await _collect(db, company_id, rid, NativeScope(
            personnel_report_id=sid, correction_snapshot_id=correction))
        _check(witness["draft_scope"] == scope and not witness["source_blockers"])
        match = _compare_rows(kind, xml, preview["row_count"], rows)
    except ValueError:
        return dict(section, status="SOURCE_CHECK_FAILED"), body
    return dict(section, status="CURRENT_CELLS_MATCH", source_sha256=witness["comparison_sha256"],
                correction_snapshot_id=correction, **match), body


async def _salary(db, company_id, period, latest):
    if latest is None:
        return dict(status="NO_ARCHIVE"), None
    artifact = await read_regulatory_artifact(db, company_id=company_id, artifact_id=latest.id)
    _check(artifact.payroll_period_id == period.id and artifact.report_id == latest.report_id)
    section = dict(report_id=latest.report_id, version=latest.version, document_type=artifact.document_type,
                   archive_sha256=artifact.artifact_sha256, xml_sha256=artifact.xml_sha256)
    # Reuse the retained header declaration and exact reviewed identity set.
    # All payroll, tax and settlement evidence comes from a new DB read.
    request = dict(artifact.request)
    _check(request.pop("report_id", None) == latest.report_id)
    try:
        source = await capture_regulatory_artifact_source(db, company_id=company_id, payroll_period_id=period.id,
            data=RegulatoryArtifactCreate.model_validate(request))
    except ValueError:
        return dict(section, status="SOURCE_CHECK_FAILED"), None
    if source_hash(source) != artifact.source_sha256:
        return dict(section, status="SOURCE_CHANGED"), None
    section.update(status="CURRENT_PAYROLL_MATCH", source_sha256=artifact.source_sha256,
                   calculation_count=len(source["calculation_ids"]), employee_count=len(source["employee_ids"]))
    # The latest version may be a correction. Compare its entire reconstructed
    # inventory, never just the physical rows of a correcting XML.
    return section, source["original_packet"]["rows"]


def _gross(body, financial_rows, month):
    """Compare same-month accrued amounts by identity. No statutory equality is inferred."""
    if body is None or financial_rows is None:
        return dict(status="NOT_COMPARED")
    year, number = map(int, month.split("-"))
    by_person = defaultdict(Decimal)
    tax_amounts = {}
    for row in financial_rows:
        if row["role"] == "additional_relief_candidate":
            _check(row["values"].get("gross_accrued") is None)
            continue
        values = row["values"]
        identity = values["taxpayer_identity"]
        _check(row["role"] == "financial" and values["income_code"] == "101" and identity not in tax_amounts)
        tax_amounts[identity] = money(values["gross_accrued"])
    cells = defaultdict(dict)
    for cell in body:
        if cell.get("ROWNUM"):
            cells[cell.get("ROWNUM")][cell.tag] = cell.text
    _check(cells and tax_amounts)
    for fields in cells.values():
        if (fields.get("T1RXXXXG16") is None or fields.get("T1RXXXXG9") is not None
                or int(fields["T1RXXXXG102"]) != year or int(fields["T1RXXXXG101"]) != number):
            return dict(status="ALLOCATION_REVIEW")
        by_person[fields["T1RXXXXG7S"]] += money(fields["T1RXXXXG16"])
    _check(money(body.findtext("R01G16")) == sum(by_person.values()))
    different = sum(tax_amounts[key] != by_person[key] for key in tax_amounts.keys() & by_person.keys())
    absent = len(tax_amounts.keys() ^ by_person.keys())
    return dict(status="GROSS_DIFFERS" if different or absent else "GROSS_MATCH",
                persons_compared=len(tax_amounts.keys() & by_person.keys()),
                unmatched_identities=absent, different_amounts=different)


async def review_month(db, *, company_id, data: MonthReview):
    """Read fresh ERP records. No client amounts, private documents or approval decisions."""
    _check(not (db.new or db.dirty or db.deleted))
    period = await _period(db, company_id, data.month)
    drafts, latest = await _inventory(db, company_id, period.id)
    reports = {}
    reports["4df"], financial_rows = await _salary(db, company_id, period, latest)
    for kind in ("d1", "d5", "d6"):
        reports[kind], body = await _annex(db, company_id, period, kind, drafts, data)
        if kind == "d1":
            comparison = _gross(body, financial_rows, data.month)
    _check((drafts, latest) == await _inventory(db, company_id, period.id))
    _check(period == await _period(db, company_id, data.month))
    _check(not (db.new or db.dirty or db.deleted))
    result = dict(company_id=company_id, payroll_period_id=period.id, month=data.month, reports=reports,
                  accrued_gross=comparison, schema="erp-internal-annex-month-v1", review_only=True,
                  official_generation="BLOCKED", statutory_mapping_approved=False, regulator_accepted=False,
                  historical_personnel_projection_verified=False, signatory_authority_verified=False,
                  applicability_assessed=False)
    return dict(result, comparison_sha256=source_hash(result))

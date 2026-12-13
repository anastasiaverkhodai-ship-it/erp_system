"""Prepare original internal D1/D5/D6 XML from a saved ERP source.

Request data never supplies personnel rows, amounts, event dates or intervals.
The witness binds the selected source report to its current personnel projection.
It does not establish historical facts or the authority of a signatory.
"""
from base64 import b64decode
import json

from sqlalchemy import select

from app.models.company import Company
from app.models.payroll import PayrollPeriod
from app.models.payroll_annex_archive import PayrollAnnexArchive
from app.models.payroll_regulatory_report import PayrollRegulatoryReport as Report
from app.services import payroll_annex_retention as storage
from app.services.payroll_annex_personnel_check import _personnel_rows, _compare_rows
from app.services.payroll_mutation_guard import serialized_payroll_mutation
from app.services.payroll_regulatory_artifact_source import require_period
from app.services.payroll_regulatory_d1_completeness import money
from app.services.payroll_regulatory_d5_d6_workflow import digest, positive_id
from app.services.payroll_regulatory_draft_archive import create_draft_archive
from app.services.payroll_regulatory_form_fields import CONTRACT_SHA256, FormFieldError
from app.services.payroll_regulatory_hr_snapshot_store import persist_hr_review_snapshot
from app.services.payroll_regulatory_personnel_snapshot import reconcile_saved_personnel
from app.services.payroll_regulatory_source_snapshot_service import persist_regulatory_source_snapshot
from app.services.payroll_regulatory_xsd_contract import FORMS, HASHES

_D1_DECLARED = {"insured_category", "special_service"}


def _require(ok):
    if not ok:
        raise FormFieldError("Native sources are incomplete, changed or inconsistent")


async def _target(db, company_id, report_id):
    positive_id(company_id, "company")
    positive_id(report_id, "report")
    _require(not (db.new or db.dirty or db.deleted))
    row = (await db.execute(select(
        Report.report_kind, Report.revision, PayrollPeriod.id, PayrollPeriod.status,
        PayrollPeriod.year, PayrollPeriod.month, PayrollPeriod.start_date, PayrollPeriod.end_date,
    ).select_from(Report).join(Company, Company.id == Report.company_id).join(
        PayrollPeriod, (PayrollPeriod.id == Report.payroll_period_id)
        & (PayrollPeriod.company_id == Report.company_id)
    ).where(Report.id == report_id, Report.company_id == company_id,
            Company.is_active.is_(True), Report.status == "draft",
            Report.generated_at.is_(None), Report.generated_by.is_(None),
            Report.report_kind.in_(("d1", "d5", "d6"))))).one_or_none()
    if row is None:
        raise storage.ArchiveMissing()
    require_period(row)
    await storage.require_empty_draft(db, company_id=company_id, report_id=report_id)
    return dict(company_id=company_id, report_id=report_id, period_id=row.id,
                reporting_month=row.start_date.isoformat()[:7], kind=row.report_kind,
                revision=row.revision)


def _check_salary(rows, controls):
    coverage = controls["native_coverage"]
    _require(coverage["source_integrity"] == "PASS" and not coverage["missing_source_line_ids"]
             and coverage["calculation_count"] == len(rows))
    amounts = ("gross_accrued", "usc_base", "usc_accrued")
    if controls["calculations_without_monetary_candidate"] or any(
        any(row["values"].get(key) is None for key in amounts) for row in rows
    ):
        return "D1_PAYROLL_ALLOCATION_REQUIRED"
    _require(all(money(row["values"]["gross_accrued"]) == money(row["values"]["usc_base"])
                 for row in rows))
    for key, total in (("gross_accrued", "native_gross_total"), ("usc_accrued", "native_usc_total")):
        _require(sum(money(row["values"][key]) for row in rows) == money(controls[total]))
    _require(money(coverage["employer_contribution_total"]) == money(controls["native_usc_total"]))


def _requirements(scope, witness, rows):
    kind = scope["kind"]
    _require(0 < len(rows) <= 10000)
    problems = set()
    controls = witness["current_personnel_packets"][0]["controls"]
    if kind == "d1":
        issue = _check_salary(rows, controls)
        if issue:
            problems.add(issue)
    if kind == "d6":
        _require(controls["source_coverage"] == "COMPLETE")
    items, dependencies = [], set()
    for number, row in enumerate(rows, 1):
        missing = set(row["missing_required_fields"])
        values = row["values"]
        if kind == "d1":
            if missing != _D1_DECLARED or any(values.get(k) is not None for k in _D1_DECLARED):
                problems.add("D1_PERSONNEL_SOURCE_REQUIRED")
        elif missing:
            problems.add("INCOMPLETE_PERSONNEL_SOURCE")
        if kind == "d5" and not (values.get("event_start") or values.get("event_end")):
            problems.add("D5_EVENT_DATE_REQUIRED")
        if kind == "d6" and (row["checks"] != "FULL_ROW_CONTRACT_CHECKED"
                             or not values.get("special_service_code")):
            problems.add("D6_DOCUMENTED_INTERVAL_REQUIRED")
        dependencies.update(row["unresolved_dependencies"])
        # The digest binds both position and native source. No ID document,
        # employee name, amount or input row is exposed in the response.
        fingerprint = digest(dict(scope=scope, comparison_sha256=witness["comparison_sha256"],
                                  row_no=number, source_proof=row["source_proof"]))
        item = dict(row_no=number, row_sha256=fingerprint, missing_fields=sorted(missing))
        if kind == "d1":
            item["payroll_calculation_id"] = row["source_proof"]["payroll_calculation_id"]
        items.append(item)
    return dict(kind=kind, draft_scope=scope, personnel_report_id=witness["report_id"],
                comparison_sha256=witness["comparison_sha256"], rows=items,
                source_blockers=sorted(problems), source_dependencies=sorted(dependencies),
                historical_personnel_projection_verified=False, signatory_authority_verified=False,
                statutory_mapping_approved=False, regulator_accepted=False, official_generation="BLOCKED")


async def _collect(db, company_id, report_id, data):
    scope = await _target(db, company_id, report_id)
    kind = scope["kind"]
    witness = await reconcile_saved_personnel(
        db, company_id=company_id, payroll_period_id=scope["period_id"], kind=kind,
        report_id=data.personnel_report_id, correction_snapshot_id=data.correction_snapshot_id)
    # Derive the expected contract locally. Never accept scope or schema hashes
    # from the personnel request, even if its own checksum is consistent.
    contract = dict(preview=dict(draft_scope=scope, form_code=FORMS[kind]),
                    field_contract_sha256=CONTRACT_SHA256, schema_sha256=HASHES[FORMS[kind]],
                    common_types_sha256=HASHES["common_types"])
    rows = _personnel_rows(contract, witness, data.personnel_report_id)
    return _requirements(scope, witness, rows), rows


async def requirements(db, *, company_id, report_id, data):
    info, _ = await _collect(db, company_id, report_id, data)
    return info


@serialized_payroll_mutation(FormFieldError)
async def capture(db, *, company_id, report_id, data):
    """Explicitly retain a separate source revision. Never populate the XML draft."""
    _require(not (db.new or db.dirty or db.deleted))
    source_id = data.personnel_report_id
    _require(source_id != report_id)
    async with db.begin_nested():
        target = await _target(db, company_id, report_id)
        ids = sorted((source_id, report_id))
        drafts = (await db.scalars(select(Report.id).where(
            Report.company_id == company_id, Report.id.in_(ids),
            Report.payroll_period_id == target["period_id"], Report.report_kind == target["kind"],
            Report.status == "draft", Report.generated_at.is_(None), Report.generated_by.is_(None),
        ).order_by(Report.id).with_for_update())).all()
        _require(drafts == ids)
        _require(not await db.scalar(select(PayrollAnnexArchive.id).where(
            PayrollAnnexArchive.company_id == company_id, PayrollAnnexArchive.report_id.in_(ids)).limit(1)))
        persist = persist_regulatory_source_snapshot if target["kind"] == "d1" else persist_hr_review_snapshot
        await persist(db, company_id=company_id, payroll_regulatory_report_id=source_id)
        result = await requirements(db, company_id=company_id, report_id=report_id, data=data)
        _require(result["draft_scope"] == target)
    return result


def _assemble(info, rows, data):
    _require(not info["source_blockers"] and info["comparison_sha256"] == data.comparison_sha256)
    _require(len(data.supplements) == (len(rows) if info["kind"] == "d1" else 0))
    values = []
    for item, native in zip(info["rows"], rows, strict=True):
        row = dict(native["values"])
        if info["kind"] == "d1":
            addition = data.supplements[len(values)]
            _require(addition.row_no == item["row_no"] and addition.row_sha256 == item["row_sha256"]
                     and set(item["missing_fields"]) == _D1_DECLARED
                     and all(row.get(key) is None for key in _D1_DECLARED))
            row.update(insured_category=addition.insured_category, special_service=addition.special_service)
        values.append(row)
    target = info["draft_scope"]
    return dict(company_id=target["company_id"], report_id=target["report_id"], kind=info["kind"],
                rows=values, declaration=data.declaration, tax_office_code=data.tax_office_code,
                document_number=data.document_number)


def _controls(info, rows, content):
    packet = json.loads(content)
    preview = packet["preview"]
    _require(packet["document_type"] == "original" and preview["draft_scope"] == info["draft_scope"])
    coverage = _compare_rows(info["kind"], b64decode(packet["xml_base64"], validate=True),
                             preview["row_count"], rows)
    return dict(**coverage, comparison_sha256=info["comparison_sha256"],
                personnel_report_id=info["personnel_report_id"], source_dependencies=info["source_dependencies"],
                historical_personnel_projection_verified=False, signatory_authority_verified=False)


async def preview(db, *, company_id, report_id, data):
    info, rows = await _collect(db, company_id, report_id, data)
    draft = await create_draft_archive(db, **_assemble(info, rows, data))
    return draft, _controls(info, rows, draft.content)


async def save(db, *, company_id, report_id, actor_id, data):
    """The API owns the transaction. An unsuccessful post-insert check must roll back."""
    info, rows = await _collect(db, company_id, report_id, data)
    sources = _assemble(info, rows, data)
    async with db.begin_nested():
        record = await storage.retain(db, **sources, actor_id=actor_id,
                                      request_key=data.request_key,
                                      expected_archive_sha256=data.expected_archive_sha256,
                                      native_comparison_sha256=info["comparison_sha256"])
        checks = _controls(info, rows, record.content)
        # Re-read after the archive locks. Detect changed evidence even if it
        # renders exactly the same physical cell values.
        latest, _ = await _collect(db, company_id, report_id, data)
        _require(latest == info)
    return record, checks


async def replay(db, *, company_id, report_id, data):
    info, rows = await _collect(db, company_id, report_id, data)
    record, matched = await storage.reconcile_by_report(
        db, **_assemble(info, rows, data), trusted_sha256=data.trusted_sha256,
        native_comparison_sha256=info["comparison_sha256"])
    return record, dict(matched=matched, **_controls(info, rows, record.content))

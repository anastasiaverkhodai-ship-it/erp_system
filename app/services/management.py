"""Read the ledger and directory in the same PostgreSQL snapshot as the report."""
from hashlib import sha256
import json

from sqlalchemy import select

from app.models.department import Department
from app.models.management import ManagementCenter as Center, ManagementReport as Report
from app.services.management_analysis import ManagementError, analyze
from app.services.management_ledger import read_management_ledger


def fingerprint(value):
    encoded = json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)
    return sha256(encoded.encode()).hexdigest()


def request_hash(actor_id, data):
    return fingerprint([actor_id, data.model_dump(mode="json")])


async def replay(db, table, company_id, actor_id, data):
    row = await db.scalar(select(table).where(table.company_id == company_id, table.request_key == data.request_key))
    if row and row.request_hash != request_hash(actor_id, data):
        raise ManagementError("Номер запиту вже використано з іншими даними.")
    return row


def _check_revision(previous, data):
    if (previous.id if previous else None) != data.replaces_id:
        raise ManagementError("Відкрийте останню редакцію і вкажіть причину зміни.")
    return previous.revision + 1 if previous else 1


async def departments(db, company_id):
    rows = (await db.execute(select(Department.id, Department.code, Department.name)
                            .where(Department.company_id == company_id, Department.is_active.is_(True))
                            .order_by(Department.code, Department.id))).mappings()
    return {r.id: dict(r) for r in rows}


def center_view(row, units):
    return dict(id=row.id, code=row.code, name=row.name, kind=row.kind, active=row.active, revision=row.revision,
                department=units.get(row.department_id), linked=row.department_id is not None)


async def directory(db, company_id, units):
    latest = select(Center).where(Center.company_id == company_id).distinct(Center.code).order_by(
        Center.code, Center.revision.desc())
    return {row.id: center_view(row, units) for row in await db.scalars(latest)}


async def new_center(db, company_id, actor_id, data, can_departments):
    prior = await replay(db, Center, company_id, actor_id, data)
    if prior:
        return prior
    previous = await db.scalar(select(Center).where(
        Center.company_id == company_id, Center.code == data.code).order_by(Center.revision.desc()).limit(1))
    revision = _check_revision(previous, data)
    if previous and previous.department_id is not None and not can_departments:
        raise PermissionError
    if not previous and not data.active:
        raise ManagementError("Створіть активний центр.")
    if data.department_id is not None:
        if not can_departments:
            raise PermissionError
        if data.department_id not in await departments(db, company_id):
            raise ManagementError("Оберіть активний підрозділ цього підприємства.")
    fields = ("name", "kind", "active", "department_id")
    if previous and all(getattr(previous, k) == getattr(data, k) for k in fields):
        raise ManagementError("Реквізити центру не змінилися.")
    row = Center(**data.model_dump(exclude={"replaces_id"}), revision=revision, actor_id=actor_id,
                 company_id=company_id, request_hash=request_hash(actor_id, data))
    db.add(row)
    await db.flush()
    return row


async def preview(db, company, spec):
    units = await departments(db, company.id) if spec.include_departments else {}
    current = await directory(db, company.id, units)
    centers = {i: row for i, row in current.items() if row["active"]}
    if spec.include_departments:
        for rule in spec.assignments:
            for target in rule.targets:
                center = centers.get(target.center_id)
                if center and center["linked"] and not center["department"]:
                    raise ManagementError("Підрозділ недоступний. Оновіть прив’язку центру.")
    ledger = await read_management_ledger(db, company_id=company.id, start=spec.start, end=spec.end)
    result = analyze(spec, ledger, centers)
    result.update(company_id=company.id, company_name=company.name, version="management-v1",
                  input=spec.model_dump(mode="json"))
    return dict(result, digest=fingerprint(result))


async def reviewed(db, company, data):
    current = await preview(db, company, data.report)
    if current["digest"] != data.expected_digest:
        raise ManagementError("Дані змінилися. Перерахуйте звіт.")
    return current


def summary(row):
    return dict(id=row.id, revision=row.revision, start=row.period_start, end=row.period_end,
                created_at=row.created_at, include_departments=row.include_departments)


async def history(db, company_id, can_departments):
    stmt = select(Report.id, Report.revision, Report.period_start, Report.period_end,
                  Report.created_at, Report.include_departments).where(Report.company_id == company_id)
    if not can_departments:
        stmt = stmt.where(Report.include_departments.is_(False))
    return [summary(row) for row in (await db.execute(stmt.order_by(Report.id.desc())))]


def report_view(row):
    payload = row.payload
    if (row.digest != fingerprint(payload) or payload.get("company_id") != row.company_id
            or payload.get("complete") is not True or payload.get("reconciled") is not True):
        raise ManagementError("Не вдалося підтвердити цілісність збереженого звіту.")
    return dict(summary(row), reason=row.reason, report=dict(payload, digest=row.digest))


async def save_report(db, company, actor_id, data, can_departments):
    prior = await replay(db, Report, company.id, actor_id, data)
    if prior:
        return prior
    spec = data.report
    previous = await db.scalar(select(Report).where(
        Report.company_id == company.id, Report.period_start == spec.start, Report.period_end == spec.end
    ).order_by(Report.revision.desc()).limit(1))
    if previous and previous.include_departments and not can_departments:
        raise PermissionError
    revision = _check_revision(previous, data)
    report = await reviewed(db, company, data)
    if not report["complete"]:
        raise ManagementError("Перед збереженням усуньте попередження й завершіть розподіл.")
    digest = report.pop("digest")
    if previous and digest == previous.digest:
        raise ManagementError("Така версія звіту вже збережена.")
    row = Report(company_id=company.id, actor_id=actor_id, period_start=spec.start, period_end=spec.end,
                 include_departments=spec.include_departments, request_key=data.request_key,
                 request_hash=request_hash(actor_id, data), revision=revision, reason=data.reason,
                 digest=digest, payload=report)
    db.add(row)
    await db.flush()
    return row

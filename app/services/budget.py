"""Persist only user plans. Actuals and forecasts use a fresh, read-only snapshot."""
from calendar import monthrange
from datetime import datetime
from zoneinfo import ZoneInfo

from sqlalchemy import select

from app.models.budget import BudgetPlan as Plan
from app.schemas.budget import SavePlan
from app.services.budget_actuals import read_actuals
from app.services.budget_analysis import canonical, compare, preview
from app.services.management import fingerprint
from app.services.management_analysis import ManagementError


def _identity(company_id, actor_id, data, payload):
    return fingerprint([company_id, actor_id, data.request_key, data.replaces_id,
                        data.derived_from_id, data.reason, payload])


def _summary(row):
    return dict(id=row.id, year=row.year, scenario=row.scenario, revision=row.revision,
                created_at=row.created_at, replaces_id=row.replaces_id,
                derived_from_id=row.derived_from_id, reason=row.reason)


async def history(db, company_id):
    rows = (await db.execute(select(
        Plan.id, Plan.year, Plan.scenario, Plan.revision, Plan.created_at,
        Plan.replaces_id, Plan.derived_from_id, Plan.reason,
    ).where(Plan.company_id == company_id).order_by(Plan.id.desc()))).all()
    return [_summary(r) for r in rows]


def _verify(row):
    if (row.payload.get("year") != row.year or row.payload.get("scenario") != row.scenario or
            row.request_hash != _identity(row.company_id, row.actor_id, row, row.payload)):
        raise ManagementError("Не вдалося підтвердити цілісність бюджету.")
    return row


def view(row):
    return {**_summary(row), **preview(_verify(row).payload)}


async def lookup(db, company_id, plan_id):
    row = await db.scalar(select(Plan).where(Plan.id == plan_id, Plan.company_id == company_id))
    if row is None:
        raise ManagementError("Версія бюджету недоступна для цього підприємства.")
    return _verify(row)


async def replay(db, company_id, actor_id, data):
    row = await db.scalar(select(Plan).where(Plan.company_id == company_id, Plan.request_key == data.request_key))
    if row and row.request_hash != _identity(company_id, actor_id, data, canonical(data)):
        raise ManagementError("Номер запиту вже використано з іншими даними.")
    return row


async def save(db, company_id, actor_id, data: SavePlan):
    prior = await replay(db, company_id, actor_id, data)
    if prior:
        return _verify(prior)
    if data.derived_from_id is not None:
        await lookup(db, company_id, data.derived_from_id)
    latest = await db.scalar(select(Plan).where(
        Plan.company_id == company_id, Plan.year == data.year,
        Plan.scenario == data.scenario).order_by(Plan.revision.desc()).limit(1))
    if (latest.id if latest else None) != data.replaces_id:
        raise ManagementError("Відкрийте останню версію сценарію та вкажіть причину зміни.")
    payload = canonical(data)
    if latest and _verify(latest).payload == payload:
        raise ManagementError("Така версія бюджету вже збережена.")
    row = Plan(company_id=company_id, actor_id=actor_id, year=data.year, scenario=data.scenario,
               revision=latest.revision + 1 if latest else 1, reason=data.reason, payload=payload,
               replaces_id=data.replaces_id, derived_from_id=data.derived_from_id, request_key=data.request_key,
               request_hash=_identity(company_id, actor_id, data, payload))
    db.add(row)
    await db.flush()
    return row


def _today():
    return datetime.now(ZoneInfo("Europe/Kyiv")).date()


async def analysis(db, company_id, plan_id, through):
    plan = await lookup(db, company_id, plan_id)
    today = _today()
    # Many companies create all twelve accounting periods in advance. Future
    # periods must not turn a forecast into a series of apparent zero sales.
    last = max(0, min(through, (today.year - plan.year) * 12 + today.month))
    actuals = (await read_actuals(db, company_id, plan.year, last) if last else
               dict(months=[], warnings=[], sources=[]))
    for month in range(last + 1, through + 1):
        actuals["months"].append(dict(month=month, available=False,
            warnings=[f"{month:02d}.{plan.year} — майбутній місяць."]))
    if plan.year == today.year and last == today.month and today.day < monthrange(today.year, last)[1]:
        actuals["warnings"].append("Поточний місяць ще триває. Його проведені суми можуть змінитися. "
                                   "Для прогнозу за завершеними місяцями оберіть попередній місяць.")
    return dict(plan=_summary(plan), as_of=today.isoformat(), **compare(plan.payload, actuals, through))

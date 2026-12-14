"""Ordinary resident, calendar year 2026. All writes are caller-transactional."""
from datetime import date
from decimal import Decimal, ROUND_HALF_UP
from hashlib import sha256
import json

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.accounting_period import AccountingPeriod
from app.models.company import Company
from app.models.journal_entry import JournalEntry, JournalEntryStatus
from app.models.profit_tax import ProfitTaxDraft as Draft, ProfitTaxProfile as Profile
from app.schemas.profit_tax import Calculate, ProfileCreate, SaveDraft
from app.services.profit_tax_ledger import read_profit_ledger
from app.services.profit_tax_am import build_am
from app.services.profit_tax_ri import project_ri
from app.services.profit_tax_rules import (
    QUARTER_ENDS, YEAR_END, calculate_profit_tax, period_for,
)

RULES = "UA-standard-2026-v2"


class TaxConflict(ValueError):
    """Public business error. Do not expose documents or SQL errors through it."""


def fingerprint(data):
    return sha256(json.dumps(data, sort_keys=True, ensure_ascii=False, allow_nan=False,
                             separators=(",", ":")).encode()).hexdigest()


def request_digest(actor_id, data):
    content = data.model_dump(mode="json")
    if isinstance(data, SaveDraft):
        # Preserve retries for a request originally hashed by the v1 serializer.
        facts = content["calculation"]
        if not facts["assets"]:
            facts.pop("assets")
        for item in facts["adjustments"]:
            for key in ("asset_id", "grant_limit"):
                if item[key] is None:
                    item.pop(key)
    return fingerprint([actor_id, content])


async def active_company(db, company_id, *, lock=False):
    stmt = select(Company).where(Company.id == company_id, Company.is_active.is_(True))
    company = await db.scalar((stmt.with_for_update() if lock else stmt).execution_options(populate_existing=True))
    if not company or company.chart_of_accounts_template != "general_291":
        raise TaxConflict("Потрібне активне підприємство із загальним планом рахунків № 291.")
    return company


async def latest_profile(db, company_id):
    return await db.scalar(select(Profile).where(
        Profile.company_id == company_id, Profile.tax_year == YEAR_END.year,
    ).order_by(Profile.revision.desc()).limit(1))


async def require_profile(db, company_id, profile_id):
    profile = await latest_profile(db, company_id)
    if not profile or profile.id != profile_id:
        raise TaxConflict("Оберіть чинну версію податкових налаштувань підприємства.")
    return profile


async def latest_draft(db, company_id, end):
    return await db.scalar(select(Draft).where(
        Draft.company_id == company_id, Draft.period_end == end,
    ).order_by(Draft.revision.desc()).limit(1))


async def replay(db, model, company_id, actor_id, data):
    row = await db.scalar(select(model).where(
        model.company_id == company_id, model.request_key == data.request_key))
    if row and row.request_hash != request_digest(actor_id, data):
        raise TaxConflict("Цей ключ уже використано для іншого запиту.")
    return row


def profile_view(profile):
    if profile is None:
        return None
    _, frequency = period_for(end=YEAR_END, prior_income=profile.prior_income)
    periods = QUARTER_ENDS if frequency == "quarterly" else (YEAR_END,)
    return dict(id=profile.id, company_id=profile.company_id, tax_year=profile.tax_year,
                regime=profile.regime, prior_income=format(profile.prior_income, ".2f"),
                source=profile.source, revision=profile.revision, reason=profile.reason,
                periods=[d.isoformat() for d in periods], frequency=frequency)


async def configure(db: AsyncSession, company_id: int, actor_id: int, data: ProfileCreate):
    await active_company(db, company_id, lock=True)
    existing = await replay(db, Profile, company_id, actor_id, data)
    if existing:
        return existing
    last = await latest_profile(db, company_id)
    if (last.id if last else None) != data.replaces_id:
        raise TaxConflict("Налаштування вже змінено. Перечитайте поточну версію.")
    if last and last.prior_income == data.prior_income and last.source == data.source:
        raise TaxConflict("Немає змін у даних підприємства.")
    profile = Profile(company_id=company_id, actor_id=actor_id, tax_year=data.tax_year,
                      regime=data.regime, prior_income=data.prior_income, source=data.source,
                      revision=last.revision + 1 if last else 1, reason=data.reason,
                      request_key=data.request_key, request_hash=request_digest(actor_id, data))
    db.add(profile)
    await db.flush()
    return profile


def draft_view(row):
    if row.digest != fingerprint(row.payload):
        raise TaxConflict("Контрольна сума збереженого розрахунку не збігається.")
    return dict(id=row.id, revision=row.revision, reason=row.reason,
                digest=row.digest, payload=row.payload)


async def _previous(db, company_id, data, frequency):
    index = QUARTER_ENDS.index(data.period_end)
    if not index or frequency == "annual":
        if data.previous_draft_id is not None:
            raise TaxConflict("Перший звітний період не має попереднього розрахунку.")
        return Decimal(0)
    prior = await latest_draft(db, company_id, QUARTER_ENDS[index - 1])
    if not prior or prior.id != data.previous_draft_id or prior.profile_id != data.profile_id:
        raise TaxConflict("Потрібна актуальна чернетка попереднього періоду цього року.")
    verified = draft_view(prior)["payload"]
    if verified.get("rules") != RULES or not verified.get("ri", {}).get("complete"):
        raise TaxConflict("Перевірте рядки РІ та оновіть попередній розрахунок за чинними правилами.")
    prior_data = Calculate.model_validate(verified["input"])
    if prior_data.period_end != prior.period_end or prior_data.profile_id != prior.profile_id:
        raise TaxConflict("Не збігається період або профіль попередньої чернетки.")
    refreshed = await preview(db, company_id, prior_data)
    if refreshed["digest"] != prior.digest:
        raise TaxConflict("Змінилась основа попереднього розрахунку. Спочатку виправте його.")
    return Decimal(prior.payload["result"]["tax"])


async def _validate_periods(db, company_id, start, end):
    periods = (await db.scalars(select(AccountingPeriod).where(
        AccountingPeriod.company_id == company_id, AccountingPeriod.year == end.year,
        AccountingPeriod.month <= end.month,
    ).order_by(AccountingPeriod.month))).all()
    from calendar import monthrange
    expected = [(date(end.year, m, 1), date(end.year, m, monthrange(end.year, m)[1]))
                for m in range(1, end.month + 1)]
    if [(p.start_date, p.end_date) for p in periods] != expected:
        raise TaxConflict("Немає повного набору календарних місяців від початку року.")
    pending = await db.scalar(select(JournalEntry.id).where(
        JournalEntry.company_id == company_id, JournalEntry.entry_date.between(start, end),
        JournalEntry.status == JournalEntryStatus.DRAFT,
    ).limit(1))
    if pending:
        raise TaxConflict("Спочатку перевірте непроведені записи Головної книги.")


async def preview(db: AsyncSession, company_id: int, data: Calculate):
    company = await active_company(db, company_id)
    profile = await require_profile(db, company_id, data.profile_id)
    start, frequency = period_for(end=data.period_end, prior_income=profile.prior_income)
    await _validate_periods(db, company_id, start, data.period_end)
    previous = await _previous(db, company_id, data, frequency)
    ledger = await read_profit_ledger(db, company_id=company_id, start=start, end=data.period_end)
    if ledger["warnings"]:
        raise TaxConflict(ledger["warnings"][0])
    am = None
    if data.differences_mode == "all":
        am = await build_am(db, company_id=company_id, end=data.period_end,
                            assets=[a.model_dump(mode="json") for a in data.assets])
    ri = project_ri(data, am)
    increases, decreases = int(ri["increase"]), int(ri["decrease"])
    result = calculate_profit_tax(
        end=data.period_end, prior_income=profile.prior_income, income=ledger["income"],
        expenses=ledger["expenses"], differences_mode=data.differences_mode,
        increase=Decimal(increases), decrease=Decimal(decreases), previous_tax=previous,
    )
    def whole(n):
        return str(n.quantize(Decimal(1), rounding=ROUND_HALF_UP) or 0)

    indicators = {
        "01": whole(ledger["income"]), "02": whole(result["financial_result"]),
        "03": ri["net"], "04": str(result["taxable_result"]),
        "06": str(result["tax"]), "17": str(result["tax"]),
        "18": str(previous), "19": str(result["tax_due"]),
    }
    payload = dict(
        kind="internal", official_generation="BLOCKED", rules=RULES,
        company_id=company_id, company_name=company.name, profile_id=profile.id,
        profile=profile_view(profile), period_start=start.isoformat(), period_end=data.period_end.isoformat(),
        input=data.model_dump(mode="json"), lines=ledger["lines"], am=am, ri=ri,
        income=format(ledger["income"], ".2f"), expenses=format(ledger["expenses"], ".2f"),
        increase=str(increases), decrease=str(decreases), previous_tax=str(previous),
        result={k: str(v) for k, v in result.items()}, indicators=indicators,
    )
    return {"digest": fingerprint(payload), "payload": payload}


async def save_draft(db: AsyncSession, company_id: int, actor_id: int, data: SaveDraft):
    await active_company(db, company_id, lock=True)
    existing = await replay(db, Draft, company_id, actor_id, data)
    if existing:
        return existing
    facts = data.calculation
    last = await latest_draft(db, company_id, facts.period_end)
    if (last.id if last else None) != data.replaces_id:
        raise TaxConflict("Чернетку вже змінено. Перечитайте останню версію.")
    if last and last.digest == data.expected_digest:
        raise TaxConflict("Такий розрахунок уже збережено.")
    # Posting and reversal serialize on the same monthly period rows.
    await db.execute(select(AccountingPeriod.id).where(
        AccountingPeriod.company_id == company_id, AccountingPeriod.year == facts.period_end.year,
        AccountingPeriod.month <= facts.period_end.month,
    ).order_by(AccountingPeriod.month).with_for_update())
    view = await preview(db, company_id, facts)
    if view["digest"] != data.expected_digest:
        raise TaxConflict("Дані змінилися. Повторіть розрахунок перед збереженням.")
    draft = Draft(company_id=company_id, actor_id=actor_id, profile_id=facts.profile_id,
                  tax_year=facts.period_end.year, period_end=facts.period_end,
                  revision=last.revision + 1 if last else 1, reason=data.reason,
                  request_key=data.request_key, request_hash=request_digest(actor_id, data),
                  payload=view["payload"], digest=view["digest"])
    db.add(draft)
    await db.flush()
    return draft


async def reconcile(db, company_id, draft_id):
    """Compare against actual ledger turnover without changing it or the snapshot."""
    from app.services.profit_tax_ledger import read_current_tax

    row = await db.scalar(select(Draft).where(Draft.id == draft_id, Draft.company_id == company_id))
    if not row:
        raise TaxConflict("Чернетку не знайдено.")
    current = await _verified_current(db, row)
    data = await read_current_tax(db, company_id=company_id, start=date(row.tax_year, 1, 1),
                                  end=row.period_end)
    if data is None:
        raise TaxConflict("Потрібна ручна перевірка складених або відстрочених записів за рахунком 98.")
    amount, ids = data
    tax = Decimal(current["payload"]["result"]["tax"])
    return dict(draft_id=draft_id, expected=format(tax, ".2f"), recorded=format(amount, ".2f"),
                difference=format(tax - amount, ".2f"), journal_ids=ids,
                status="matched" if tax == amount else "review")


async def _verified_current(db, row):
    company_id, draft_id = row.company_id, row.id
    # Same lock order as save_draft. Keep the report and its reconciliation
    # on one revision, including when a waiver omits the AM worksheet.
    await db.execute(select(Company.id).where(Company.id == company_id).with_for_update(read=True))
    await db.execute(select(AccountingPeriod.id).where(
        AccountingPeriod.company_id == company_id, AccountingPeriod.year == row.period_end.year,
        AccountingPeriod.month <= row.period_end.month,
    ).order_by(AccountingPeriod.month).with_for_update(read=True))
    last = await latest_draft(db, company_id, row.period_end)
    if not last or last.id != draft_id:
        raise TaxConflict("Для звірки оберіть останню редакцію розрахунку.")
    facts = Calculate.model_validate(draft_view(row)["payload"]["input"])
    current = await preview(db, company_id, facts)
    if current["digest"] != row.digest:
        raise TaxConflict("Джерела змінилися. Перерахуйте податок перед звіркою.")
    return current


async def verified_report(db, row):
    from app.services.profit_tax_report import build_report
    await _verified_current(db, row)
    previous = None
    if row.revision > 1:
        prior = await db.scalar(select(Draft).where(
            Draft.company_id == row.company_id, Draft.period_end == row.period_end,
            Draft.revision == row.revision - 1))
        if not prior:
            raise TaxConflict("Відсутня попередня версія.")
        previous = draft_view(prior)
    return build_report(draft_view(row), previous=previous)

"""Reconcile the ordinary 2026 fixed-asset register and project internal AM rows."""
from datetime import date
from decimal import Context, Decimal, ROUND_HALF_UP, localcontext

from sqlalchemy import and_, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.account import Account
from app.models.fixed_asset import FixedAsset, FixedAssetStatus
from app.models.fixed_asset_commissioning import FixedAssetCommissioning
from app.models.fixed_asset_depreciation import FixedAssetDepreciation
from app.models.journal_entry import JournalEntry, JournalEntryStatus
from app.models.journal_entry_line import JournalEntryLine
from app.services.profit_tax_depreciation import _GROUPS, _lock_company, read_tax_depreciation
from app.services.profit_tax_rules import QUARTER_ENDS, YEAR_START, ProfitTaxRuleError


_FIELDS = {"asset_id", "tax_group", "business_use", "no_special_rules", "source"}
_ZERO = Decimal("0.00")


def _confirmations(assets):
    if not isinstance(assets, list):
        raise ProfitTaxRuleError("Потрібен перелік перевірених об’єктів для АМ.")
    result = {}
    for item in assets:
        if not isinstance(item, dict) or set(item) != _FIELDS:
            raise ProfitTaxRuleError("Перевірте склад реквізитів ОЗ для АМ.")
        key = item["asset_id"]
        if type(key) is not int or not 0 < key <= 2147483647:
            raise ProfitTaxRuleError("Невірний номер картки ОЗ для АМ.")
        if key in result:
            raise ProfitTaxRuleError(f"Картку ОЗ №{key} зазначено повторно.")
        result[key] = item
    return result


async def _inventory(db, company_id, end):
    # Current status alone misses suspensions, disposals and reversals. Check
    # historical events as well. A draft purchase is not a commissioned asset.
    live = select(FixedAsset.id).where(
        FixedAsset.company_id == company_id, or_(
            FixedAsset.in_service_date <= end,
            and_(FixedAsset.in_service_date.is_(None), FixedAsset.acquisition_date <= end,
                 FixedAsset.status.not_in([FixedAssetStatus.DRAFT, FixedAssetStatus.READY_FOR_COMMISSIONING]))
        ))
    opened = select(FixedAssetCommissioning.fixed_asset_id).where(
        FixedAssetCommissioning.company_id == company_id,
        FixedAssetCommissioning.commissioning_date <= end)
    charged = select(FixedAssetDepreciation.fixed_asset_id).where(
        FixedAssetDepreciation.company_id == company_id,
        or_(FixedAssetDepreciation.period_start <= end, FixedAssetDepreciation.posting_date <= end))
    return set(await db.scalars(live.union(opened, charged)))


def _events(details):
    """Match by event, not by a net amount that can hide duplicate postings."""
    expected = {}
    purchases = set()
    for item in details:
        line = item["purchase_line_id"]
        if line in purchases:
            raise ProfitTaxRuleError("Один дебет придбання повторно використано у картках ОЗ.")
        purchases.add(line)
        opening = item["commissioning_journal_id"]
        if opening in expected:
            raise ProfitTaxRuleError("Повторне використання проводки введення в експлуатацію.")
        expected[opening] = (_GROUPS[item["tax_group"]][0], Decimal(item["original_cost"]))
        for month in item["months"]:
            key = month["journal_id"]
            if key in expected:
                raise ProfitTaxRuleError("Проводку амортизації враховано більше одного разу.")
            expected[key] = ("131", -Decimal(month["book"]))
    return expected


async def _reconcile(db, company_id, end, details):
    expected = _events(details)
    # Catch manual book movements, uncatalogued assets, intangibles and
    # unsupported asset groups even when no card was supplied. Account 15
    # contains capital investments, not yet in use.
    delta = JournalEntryLine.debit - JournalEntryLine.credit
    relevant = select(JournalEntry.id, JournalEntry.status, Account.code, delta).select_from(
        JournalEntry).join(JournalEntryLine, JournalEntryLine.journal_entry_id == JournalEntry.id).join(
        Account, Account.id == JournalEntryLine.account_id).where(
        JournalEntry.company_id == company_id, Account.company_id == company_id,
        func.left(Account.code, 2).in_(["10", "11", "12", "13", "16"]))
    opening = relevant.with_only_columns(Account.id).where(
        JournalEntry.entry_date < YEAR_START,
        JournalEntry.status.in_([JournalEntryStatus.POSTED, JournalEntryStatus.REVERSED])
    ).group_by(Account.id).having(func.sum(delta) != 0).limit(1)
    if await db.scalar(opening) is not None:
        raise ProfitTaxRuleError("Є залишки необоротних активів на початок року. Потрібна окрема звірка АМ.")
    movements = await db.execute(relevant.where(
        JournalEntry.entry_date.between(YEAR_START, end)
    ).order_by(JournalEntry.id, JournalEntryLine.id))
    for journal_id, status, code, amount in movements:
        match = expected.pop(journal_id, None)
        if (match is None or status != JournalEntryStatus.POSTED or not code.startswith(match[0])
                or amount != match[1]):
            raise ProfitTaxRuleError(f"Потрібна звірка проводки №{journal_id} з реєстром АМ.")
    if expected:
        raise ProfitTaxRuleError("У Головній книзі відсутні проведення, необхідні для АМ.")


def _whole(value):
    return str(value.quantize(Decimal(1), rounding=ROUND_HALF_UP))


def _project(company_id, end, details):
    # All accepted assets were commissioned this year. Tax carrying amount
    # includes salvage value (PCU 14.1.9). Only the amortizable base excludes it.
    rows = []
    book = sum((Decimal(item["book_depreciation"]) for item in details), _ZERO)
    tax = sum((Decimal(item["tax_depreciation"]) for item in details), _ZERO)
    for group in sorted(_GROUPS):
        members = [item for item in details if item["tax_group"] == group]
        if members:
            cost = sum(Decimal(item["original_cost"]) for item in members)
            charge = sum(Decimal(item["tax_depreciation"]) for item in members)
            rows.append(dict(code=f"A{group}", tax_group=group, opening="0",
                             closing=_whole(cost - charge), tax=_whole(charge),
                             asset_ids=[item["asset_id"] for item in members]))
    # A17 is the sum of the displayed groups. In this scope H7 is absent.
    tax_total = str(sum(int(row["tax"]) for row in rows))
    closing = str(sum(int(row["closing"]) for row in rows))
    a17 = dict(code="A17", opening="0", closing=closing, tax=tax_total) if rows else None
    return dict(company_id=company_id, end=end.isoformat(), rows=rows, a17=a17,
                assets=details, book_total=_whole(book), tax_total=tax_total,
                book_exact=str(book), tax_exact=str(tax))


async def build_am(db: AsyncSession, *, company_id: int, end: date, assets: list[dict]) -> dict:
    """Only complete tenant-specific results can feed the internal RI calculation."""
    if type(company_id) is not int or not 0 < company_id <= 2147483647:
        raise ProfitTaxRuleError("Невірний ідентифікатор підприємства для АМ.")
    if type(end) is not date or end not in QUARTER_ENDS:
        raise ProfitTaxRuleError("Оберіть кінець кварталу за 2026 рік для АМ.")
    confirmed = _confirmations(assets)
    if db.new or db.dirty or db.deleted:
        raise ProfitTaxRuleError("Спершу збережіть зміни перед звіркою АМ.")
    with db.no_autoflush, localcontext(Context(prec=32, rounding=ROUND_HALF_UP)):
        await _lock_company(db, company_id)
        inventory = await _inventory(db, company_id, end)
        if confirmed.keys() - inventory:
            raise ProfitTaxRuleError("Зазначено зайву картку ОЗ для підприємства або періоду.")
        missing = sorted(inventory - confirmed.keys())
        if missing:
            sample = ", ".join(map(str, missing[:10]))
            raise ProfitTaxRuleError(f"Бракує підтвердження ОЗ для АМ ({len(missing)}). Картки №{sample}.")
        details = []
        for asset_id in sorted(inventory):
            try:
                item = await read_tax_depreciation(
                    db, company_id=company_id, end=end, **confirmed[asset_id])
            except ProfitTaxRuleError as error:
                raise ProfitTaxRuleError(f"Картка ОЗ №{asset_id}. {error}") from error
            details.append(item)
        await _reconcile(db, company_id, end, details)
        return _project(company_id, end, details)

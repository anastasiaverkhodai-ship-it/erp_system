"""Reconcile one standard 2026 straight-line asset for an internal RI preview."""
from calendar import monthrange
from datetime import date
from decimal import Context, Decimal, ROUND_HALF_UP, localcontext

from sqlalchemy import exists, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.account import Account
from app.models.company import Company
from app.models.fixed_asset import (
    FixedAsset, FixedAssetCardHistory, FixedAssetDepreciationMethod,
    FixedAssetGroup, FixedAssetStatus,
)
from app.models.fixed_asset_acquisition import FixedAssetAcquisitionCost, FixedAssetAcquisitionCostType
from app.models.fixed_asset_commissioning import FixedAssetCommissioning
from app.models.fixed_asset_depreciation import FixedAssetDepreciation
from app.models.fixed_asset_disposal import FixedAssetDisposal
from app.models.fixed_asset_opening_balance import FixedAssetOpeningBalance
from app.models.fixed_asset_repair_improvement import FixedAssetRepairImprovement
from app.models.fixed_asset_revaluation_impairment import FixedAssetRevaluationImpairment
from app.models.journal_entry import JournalEntry, JournalEntryStatus
from app.models.journal_entry_line import JournalEntryLine
from app.services.chart_of_accounts_template_types import ChartOfAccountsTemplateType
from app.services.profit_tax_rules import QUARTER_ENDS, YEAR_START, ProfitTaxRuleError, _amount
from app.services.ukrainian_chart_synthetic_metadata import get_ukrainian_synthetic_account_metadata


# PCU 138.3.3, ordinary assets only. Chart 291 is a consistency check,
# not a way to infer the tax group or entitlement to a shorter term.
_GROUPS = {4: ("104", 60), 5: ("105", 60), 6: ("106", 48)}
_METHOD = FixedAssetDepreciationMethod.STRAIGHT_LINE


def _schedule(*, in_service_date: date, end: date, tax_group: int, original_cost: Decimal,
              salvage_value: Decimal, useful_life_months: int) -> tuple[int, list[tuple]]:
    if type(end) is not date or end not in QUARTER_ENDS:
        raise ProfitTaxRuleError("Оберіть кінець кварталу за 2026 рік.")
    if type(in_service_date) is not date or not YEAR_START <= in_service_date <= end:
        raise ProfitTaxRuleError("Потрібне введення в експлуатацію у звітному періоді 2026 року.")
    if type(tax_group) is not int or tax_group not in _GROUPS:
        raise ProfitTaxRuleError("Підтримано звичайні об’єкти груп 4, 5 та 6.")
    if type(useful_life_months) is not int or useful_life_months <= 12:
        raise ProfitTaxRuleError("Строк використання має перевищувати один рік.")
    cost = _amount(original_cost, "Первісна вартість")
    salvage = _amount(salvage_value, "Ліквідаційна вартість")
    if cost <= 20000 or salvage >= cost:
        raise ProfitTaxRuleError("Потрібна вартість понад 20 000 грн та додатна база амортизації.")
    tax_life = max(useful_life_months, _GROUPS[tax_group][1])
    with localcontext(Context(prec=32, rounding=ROUND_HALF_UP)):
        base = cost - salvage
        book = (base / useful_life_months).quantize(Decimal("0.01"))
        tax = (base / tax_life).quantize(Decimal("0.01"))
        count = end.month - in_service_date.month
        if count and (not tax or book * count > base or tax * count > base):
            raise ProfitTaxRuleError("Залишок після округлення потребує окремої перевірки.")
        # In 2026 this is at most month 11 of a life longer than one year.
        return tax_life, [(date(end.year, month, monthrange(end.year, month)[1]), book, tax)
                          for month in range(in_service_date.month + 1, end.month + 1)]


def _scope(model, asset):
    return (model.company_id == asset.company_id, model.fixed_asset_id == asset.id)


def _matches(account, prefixes):
    if not account or not account.code.startswith(prefixes):
        return False
    meta = get_ukrainian_synthetic_account_metadata(
        template_type=ChartOfAccountsTemplateType.GENERAL_291, code=account.code[:2])
    return (account.is_active and account.is_postable and account.account_type == meta.account_type
            and account.normal_balance == meta.normal_balance)


async def _check_history(db, asset):
    history = FixedAssetCardHistory
    conflicts = [exists().where(*_scope(model, asset)) for model in (
        FixedAssetOpeningBalance, FixedAssetRepairImprovement,
        FixedAssetRevaluationImpairment, FixedAssetDisposal,
    )]
    conflicts.append(exists().where(*_scope(history, asset), or_(
        history.status.in_([FixedAssetStatus.SUSPENDED, FixedAssetStatus.DISPOSED]),
        history.asset_group_id != asset.asset_group_id,
        history.depreciation_method != asset.depreciation_method,
        history.useful_life_months != asset.useful_life_months,
        history.salvage_value != asset.salvage_value,
        history.expected_output.is_not(None),
    )))
    if await db.scalar(select(or_(*conflicts))):
        raise ProfitTaxRuleError("Зміни картки, рух або початкові залишки ОЗ потребують окремої перевірки.")


def _posted(journal, when):
    return (journal.status == JournalEntryStatus.POSTED and journal.entry_date == when
            and journal.posted_at is not None and journal.reversal_of_id is None
            and journal.reversed_at is None)


async def _purchase(db, asset):
    cost = FixedAssetAcquisitionCost
    rows = (await db.execute(
        select(cost, JournalEntryLine, JournalEntry, Account)
        .join(JournalEntryLine, JournalEntryLine.id == cost.source_journal_entry_line_id)
        .join(JournalEntry, JournalEntry.id == JournalEntryLine.journal_entry_id)
        .join(Account, Account.id == JournalEntryLine.account_id)
        .where(*_scope(cost, asset), JournalEntry.company_id == asset.company_id,
               Account.company_id == asset.company_id).execution_options(populate_existing=True)
    )).all()
    if len(rows) != 1:
        raise ProfitTaxRuleError("Потрібне одне підтверджене придбання без розподілу витрат.")
    purchase, line, journal, account = rows[0]
    if (purchase.cost_type != FixedAssetAcquisitionCostType.ACQUISITION
            or purchase.reversal_of_id is not None or not _matches(account, "152")
            or not _posted(journal, asset.acquisition_date)
            or not asset.acquisition_date <= purchase.recognition_date <= asset.in_service_date
            or line.debit != purchase.amount or line.credit != 0
            or purchase.amount != asset.original_cost):
        raise ProfitTaxRuleError("Вартість або дата придбання не збігається з документами ОЗ.")
    openings = (await db.scalars(select(FixedAssetCommissioning).where(
        *_scope(FixedAssetCommissioning, asset)).execution_options(populate_existing=True))).all()
    snapshot = [{"cost_id": purchase.id, "account_id": line.account_id, "amount": str(purchase.amount)}]
    if (len(openings) != 1 or openings[0].reversal_of_id is not None
            or openings[0].commissioning_date != asset.in_service_date
            or openings[0].cost_snapshot != snapshot):
        raise ProfitTaxRuleError("Не підтверджено дату та склад вартості введення ОЗ.")
    return journal.id, line.id, line.account_id, openings[0].id


async def _journals(db, asset, commissioning_id, capital_id, records):
    """Match the two journal lines for each event, including commissioning."""
    expected = {(commissioning_id, None): (
        asset.in_service_date, asset.asset_account_id, capital_id, asset.original_cost)}
    for record in records:
        expected[None, record.id] = (record.posting_date, asset.depreciation_expense_account_id,
                                     asset.accumulated_depreciation_account_id, record.amount)
    rows = await db.execute(select(JournalEntry, JournalEntryLine)
        .outerjoin(JournalEntryLine, JournalEntryLine.journal_entry_id == JournalEntry.id)
        .where(JournalEntry.company_id == asset.company_id, or_(
            JournalEntry.fixed_asset_commissioning_id == commissioning_id,
            JournalEntry.fixed_asset_depreciation_id.in_([rec.id for rec in records])
        )).execution_options(populate_existing=True))
    seen = {}
    lines = {}
    for entry, line in rows:
        key = (entry.fixed_asset_commissioning_id, entry.fixed_asset_depreciation_id)
        if (key not in expected or not _posted(entry, expected[key][0]) or line is None
                or seen.setdefault(key, entry.id) != entry.id):
            raise ProfitTaxRuleError("Проводку ОЗ не проведено, змінено або дубльовано.")
        lines.setdefault(key, []).append((line.account_id, line.debit, line.credit))
    for key, (_, debit, credit, amount) in expected.items():
        if sorted(lines.get(key, [])) != sorted([(debit, amount, 0), (credit, 0, amount)]):
            raise ProfitTaxRuleError("Проводка ОЗ не відповідає сумам або рахункам картки.")
    return {key[1]: value for key, value in seen.items()}


async def _lock_company(db, company_id):
    """Share the fixed-asset lifecycle lock, including for empty inventories."""
    company = await db.scalar(select(Company.id).where(
        Company.id == company_id, Company.is_active.is_(True),
        Company.chart_of_accounts_template == ChartOfAccountsTemplateType.GENERAL_291
    ).with_for_update(read=True))
    if company is None:
        raise ProfitTaxRuleError("Потрібне активне підприємство із загальним планом рахунків.")


async def read_tax_depreciation(
    db: AsyncSession, *, company_id: int, asset_id: int, end: date, tax_group: int,
    business_use: bool, no_special_rules: bool, source: str,
) -> dict:
    """Caller confirms uninterrupted business use, equal bases and ordinary rules.

    Runs under the caller's tenant authorization and transaction. No posting,
    rounding to declaration lines, automatic RI transfer or official filing.
    """
    if any(type(n) is not int or not 0 < n <= 2147483647 for n in (company_id, asset_id)):
        raise ProfitTaxRuleError("Некоректний ідентифікатор підприємства або ОЗ.")
    if business_use is not True or no_special_rules is not True:
        raise ProfitTaxRuleError("Підтвердьте господарське використання та відсутність спеціальних правил.")
    if not isinstance(source, str) or not source.isprintable() or not 3 <= len(source.strip()) <= 240:
        raise ProfitTaxRuleError("Потрібні реквізити документа на підтвердження класифікації ОЗ.")
    if db.new or db.dirty or db.deleted:
        raise ProfitTaxRuleError("Спершу збережіть зміни перед звіркою амортизації.")
    # Serialize with fixed_asset_lifecycle_guard.lock_company. Only read data
    # already flushed by the caller, never flush unrelated pending changes.
    with db.no_autoflush, localcontext(Context(prec=32, rounding=ROUND_HALF_UP)):
        await _lock_company(db, company_id)
        asset = await db.scalar(select(FixedAsset).join(
            FixedAssetGroup, FixedAssetGroup.id == FixedAsset.asset_group_id
        ).where(FixedAsset.id == asset_id, FixedAsset.company_id == company_id,
                FixedAssetGroup.company_id == company_id, FixedAssetGroup.is_active.is_(True))
            .execution_options(populate_existing=True))
        if (asset is None or asset.status != FixedAssetStatus.IN_SERVICE
                or asset.depreciation_method != _METHOD or asset.expected_output is not None):
            raise ProfitTaxRuleError("Потрібне введене в експлуатацію ОЗ з прямолінійним методом.")
        life, schedule = _schedule(
            in_service_date=asset.in_service_date, end=end, tax_group=tax_group,
            original_cost=asset.original_cost, salvage_value=asset.salvage_value,
            useful_life_months=asset.useful_life_months)
        account_ids = (asset.asset_account_id, asset.accumulated_depreciation_account_id,
                       asset.depreciation_expense_account_id)
        accounts = {a.id: a for a in await db.scalars(select(Account).where(
            Account.company_id == company_id, Account.id.in_(account_ids)
        ).execution_options(populate_existing=True))}
        if (not _matches(accounts.get(account_ids[0]), _GROUPS[tax_group][0])
                or not _matches(accounts.get(account_ids[1]), "131")
                or not _matches(accounts.get(account_ids[2]), ("23", "91", "92", "93", "94"))):
            raise ProfitTaxRuleError("Рахунки ОЗ не відповідають підтвердженій групі або витратам.")
        await _check_history(db, asset)
        purchase_id, purchase_line, capital_id, opening_id = await _purchase(db, asset)
        model = FixedAssetDepreciation
        records = (await db.scalars(select(model).where(
            *_scope(model, asset), or_(model.period_start <= end, model.posting_date <= end,
                                     model.reversal_of_id.is_not(None))
        ).order_by(model.period_start, model.id).execution_options(populate_existing=True))).all()
        if len(records) != len(schedule):
            raise ProfitTaxRuleError("Неповна або суперечлива історія щомісячної амортизації ОЗ.")
        journals = await _journals(db, asset, opening_id, capital_id, records)
        book_total = tax_total = Decimal("0.00")
        months = []
        for record, (when, book, tax) in zip(records, schedule, strict=True):
            if (record.period_start != when.replace(day=1) or record.period_end != when
                    or record.posting_date != when or record.reversal_of_id is not None
                    or record.method != _METHOD.value or record.actual_output is not None
                    or record.expected_output is not None or record.amount != book
                    or record.accumulated_before != book_total
                    or record.accumulated_after != book_total + book):
                raise ProfitTaxRuleError(f"Розбіжність бухгалтерської амортизації ОЗ за {when:%m.%Y}.")
            book_total += book
            tax_total += tax
            months.append(dict(period_end=when.isoformat(), book=str(book), tax=str(tax),
                               depreciation_id=record.id, journal_id=journals[record.id]))
        return dict(company_id=company_id, asset_id=asset_id, end=end.isoformat(),
                    in_service_date=asset.in_service_date.isoformat(),
                    original_cost=format(asset.original_cost, ".2f"),
                    salvage_value=format(asset.salvage_value, ".2f"),
                    purchase_line_id=purchase_line, commissioning_id=opening_id,
                    tax_group=tax_group, source=source.strip(), tax_life_months=life,
                    book_life_months=asset.useful_life_months, purchase_journal_id=purchase_id,
                    commissioning_journal_id=journals[None], months=months,
                    book_depreciation=str(book_total), tax_depreciation=str(tax_total),
                    difference=str(book_total - tax_total))

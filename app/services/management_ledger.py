"""One-company, posted UAH lines for the management statement. No writes or estimates."""
from calendar import monthrange
from collections import defaultdict
from datetime import date
from decimal import Context, Decimal, localcontext
from itertools import groupby

from sqlalchemy import and_, func, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from app.models.accounting_period import AccountingPeriod as Period
from app.models.accounting_rule import AccountingRule
from app.models.company import Company
from app.models.document import Document
from app.models.fixed_asset_depreciation import FixedAssetDepreciation
from app.models.fixed_asset_disposal import FixedAssetDisposal
from app.models.journal_entry import JournalEntry as Entry, JournalEntryStatus
from app.models.journal_entry_line import JournalEntryLine as Line
from app.models.tax_invoice_correction_line import TaxInvoiceCorrectionLine as Correction
from app.models.tax_recognition_event import TaxRecognitionEvent as Tax
from app.models.vat_advance_bridge_event import VatAdvanceBridgeEvent as Bridge
from app.services.profit_tax_ledger import ZERO, _SOURCE_IDS, _classify, _movements, _vat_check


class ManagementLedgerError(ValueError):
    """The selected ledger cannot safely be used for management reporting."""


_CATEGORIES = {
    "70": "revenue", "71": "other_operating_income",
    "72": "other_income", "73": "other_income", "74": "other_income",
    "90": "cogs", "92": "administrative", "93": "selling",
    "94": "other_operating_expenses", "95": "other_expenses",
    "96": "other_expenses", "97": "other_expenses", "98": "profit_tax",
}
# These older journal references lack a composite company/source FK.
_SCOPED = {
    "document_id": Document,
    "accounting_rule_id": AccountingRule,
    "fixed_asset_depreciation_id": FixedAssetDepreciation,
    "fixed_asset_disposal_id": FixedAssetDisposal,
}


def _statement(company_id, start, end):
    original_line = aliased(Line)
    original_count = select(func.count()).select_from(original_line).where(
        original_line.journal_entry_id == Entry.reversal_of_id).correlate(Entry).scalar_subquery()
    # Reuse the same dated, company-scoped movements and line-level reversal
    # matching as the pre-tax ledger. All additional joins are at most 1:1.
    stmt = _movements(company_id, start, end).add_columns(
        Tax.currency_code.label("tax_currency"), Tax.recognized_tax_amount.label("tax_amount"),
        Bridge.currency_code.label("bridge_currency"), Bridge.bridged_tax_amount.label("bridge_amount"),
        Correction.tax_amount_delta.label("correction_delta"),
        Correction.source_kind.label("correction_kind"),
        original_count.label("original_count"),
    )
    for key, source in _SCOPED.items():
        stmt = stmt.outerjoin(source, and_(
            source.company_id == Entry.company_id, source.id == getattr(Entry, key),
        )).add_columns(source.id.label("verified_" + key))
    return stmt


def _validate(items):
    head = items[0]
    if (head.posted_at is None or len(items) < 2
            or len({row.line_id for row in items}) != len(items)
            or len({row.line_no for row in items}) != len(items)):
        raise ManagementLedgerError("Звірте повноту проведених записів та їхніх рядків.")
    for row in items:
        if not row.code or row.line_id is None or row.account_id is None:
            raise ManagementLedgerError("Перевірте належність рахунків підприємству.")
        if (not row.debit.is_finite() or not row.credit.is_finite()
                or not (row.debit > 0 == row.credit or row.credit > 0 == row.debit)):
            raise ManagementLedgerError("Перевірте суми дебету та кредиту.")
    if sum((row.debit - row.credit for row in items), ZERO):
        raise ManagementLedgerError("Не збігаються дебет та кредит проведеного запису.")
    if ((head.status == JournalEntryStatus.REVERSED) != bool(head.paired)
            or head.reversal_of_id is not None and (
                head.status != JournalEntryStatus.POSTED or head.original_count != len(items)
                or any(not row.matched_line for row in items))):
        raise ManagementLedgerError("Не вдалося підтвердити всі рядки сторно.")
    if any(head._mapping[key] != head._mapping["verified_" + key] for key in _SCOPED):
        raise ManagementLedgerError("Перевірте джерело проводки та його належність підприємству.")


def _reconcile(row, revenue, pending):
    """Match gross and VAT events without creating any extra P&L movements."""
    sign = -1 if row.reversal_of_id is not None else 1
    if row.tax_recognition_event_id is not None:
        if row.tax_currency != "UAH" or revenue and (
                not row.tax_allocation or revenue != -sign * row.tax_amount):
            raise ManagementLedgerError("Проводка не відповідає події визнання ПДВ.")
    if row.vat_advance_bridge_event_id is not None:
        if (row.bridge_currency != "UAH" or not row.bridge_allocation
                or revenue != -sign * row.bridge_amount):
            raise ManagementLedgerError("Перевірте суму ПДВ, покриту авансом.")
    if row.tax_invoice_correction_line_id is not None:
        if (row.correction_kind not in {"sales_return", "sales_value_correction"}
                or row.correction_delta is None or revenue != -sign * row.correction_delta
                or (row.correction_kind == "sales_return") != bool(row.corrected_return)):
            raise ManagementLedgerError("Перевірте проводку коригування ПДВ.")
    warnings = set()
    _vat_check(row, revenue, pending, warnings)
    if warnings:
        raise ManagementLedgerError("Перевірте суму та валюту продажу або повернення за проводкою.")


def _collect(rows):
    pending, transit = defaultdict(Decimal), defaultdict(Decimal)
    lines, warnings = [], set()
    for entry_id, group in groupby(rows, key=lambda row: row.id):
        items = list(group)
        _validate(items)
        head = items[0]
        if head.opening_balance_id is not None:
            if any(row.account_type in {"income", "expense"} for row in items):
                warnings.add(f"Перевірте початкові обороти у записі №{entry_id}.")
            continue
        if any(row.code.startswith("79") for row in items):
            warnings.add(f"Перевірте ручне закриття через рахунок 79 у записі №{entry_id}.")
            continue
        sources = {key: head._mapping[key] for key in _SOURCE_IDS if head._mapping[key] is not None}
        revenue = ZERO
        for row in items:
            kind = _classify(row.code, row.account_type)
            if row.code.startswith("98") and row.account_type == "expense":
                kind = "expenses"
            if kind is None:
                continue
            if kind == "unsupported":
                warnings.add(f"Перевірте класифікацію рахунку у записі №{entry_id}.")
                continue
            amount = row.debit - row.credit
            if kind == "allocation":
                transit[row.code] += amount
                continue
            category = _CATEGORIES[row.code[:2]]
            if kind == "income":
                amount = -amount
            if category == "revenue":
                revenue += amount
            lines.append(dict(journal_entry_id=entry_id, journal_line_id=row.line_id,
                              entry_date=row.entry_date.isoformat(), line_no=row.line_no,
                              reversal_of_id=row.reversal_of_id, original_line_id=row.matched_line,
                              account_id=row.account_id, account_code=row.code,
                              debit=format(row.debit, ".2f"), credit=format(row.credit, ".2f"),
                              kind=kind, category=category, amount=format(amount, ".2f"), sources=sources))
        _reconcile(head, revenue, pending)
    if any(pending.values()):
        raise ManagementLedgerError("За період не звірено ПДВ і виручку кожної поставки або повернення.")
    for code, residual in transit.items():
        if residual:
            warnings.add(f"Звірте розподіл витрат за рахунком {code} за період.")
    return lines, warnings


async def read_management_ledger(db: AsyncSession, *, company_id: int, start: date, end: date) -> dict:
    """Inclusive accounting dates. The caller authorizes the company and owns the read transaction."""
    if type(start) is not date or type(end) is not date or start > end:
        raise ManagementLedgerError("Перевірте межі звітного періоду.")
    with db.no_autoflush:
        chart = await db.scalar(select(Company.chart_of_accounts_template).where(
            Company.id == company_id, Company.is_active.is_(True)))
        if chart != "general_291":
            raise ManagementLedgerError("Потрібне активне підприємство із загальним планом рахунків № 291.")
        first, last = start.year * 12 + start.month, end.year * 12 + end.month
        periods = (await db.execute(select(
            Period.year, Period.month, Period.start_date, Period.end_date).where(
            Period.company_id == company_id, (Period.year * 12 + Period.month).between(first, last)))).all()
        drafts = await db.scalar(select(func.count()).select_from(Entry).where(
            Entry.company_id == company_id, Entry.entry_date.between(start, end),
            Entry.status == JournalEntryStatus.DRAFT))
        rows = await db.execute(_statement(company_id, start, end))
        with localcontext(Context(prec=48)):
            lines, warnings = _collect(rows)
    if len(periods) != last - first + 1 or any(
            start_day != date(y, m, 1) or end_day != date(y, m, monthrange(y, m)[1])
            for y, m, start_day, end_day in periods):
        warnings.add("Перевірте повноту календарних місяців у звітному періоді.")
    return dict(lines=lines, warnings=sorted(warnings), draft_count=drafts)

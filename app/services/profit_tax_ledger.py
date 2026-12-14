"""Posted UAH movements for a pre-tax reconciliation under the general 291 chart.

All amounts come from GL lines. Economic events check VAT already present in
these lines. They never add an independent second income or tax movement.
"""
from collections import defaultdict
from datetime import date
from decimal import Decimal
from itertools import groupby

from sqlalchemy import and_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from app.models.account import Account
from app.models.company import Company
from app.models.journal_entry import JournalEntry as Entry, JournalEntryStatus
from app.models.journal_entry_line import JournalEntryLine as Line
from app.models.sales_recognition_event import SalesRecognitionEvent as Sale
from app.models.sales_return_recognition_event import SalesReturnRecognitionEvent as Return
from app.models.tax_invoice_correction_line import TaxInvoiceCorrectionLine as Correction
from app.models.tax_recognition_event import TaxRecognitionEvent as Tax
from app.models.vat_advance_bridge_event import VatAdvanceBridgeEvent as Bridge
from app.services.general_ledger_service import REPORTABLE_STATUSES

ZERO = Decimal("0.00")
_INCOME = {"70", "71", "72", "73", "74"}
_EXPENSE = {"90", "92", "93", "94", "95", "96", "97"}
_ALLOCATE = {"80", "81", "82", "83", "84", "91"}
_SOURCE_IDS = tuple(col.key for col in Entry.__table__.columns
                    if col.key.endswith("_id") and col.key not in {"company_id", "reversal_of_id"})


def _classify(code, account_type):
    """Match both the Ukrainian family and the role of the company's account."""
    family = code[:2]
    if family in _INCOME and not code.startswith("705") and account_type == "income":
        return "income"  # Includes 704 deductions with their actual debit sign.
    if account_type == "expense":
        if family in _EXPENSE:
            return "expenses"
        if family in _ALLOCATE:
            return "allocation"
        if family == "98":
            return None  # Current and deferred profit tax are below the pre-tax result.
    if code.startswith(("7", "8", "9")) or account_type in {"income", "expense"}:
        return "unsupported"
    return None


def _movements(company_id, start, end):
    original = aliased(Entry)
    original_line = aliased(Line)
    reverse = aliased(Entry)
    paired = select(reverse.id).where(
        reverse.company_id == Entry.company_id, reverse.reversal_of_id == Entry.id,
        reverse.status == JournalEntryStatus.POSTED,
    ).correlate(Entry).exists()
    # Do not silently drop one side of a malformed cross-company journal.
    stmt = select(
        Entry.id, Entry.entry_date, Entry.reversal_of_id, Entry.opening_balance_id,
        Entry.status, Entry.posted_at, paired.label("paired"),
        *(getattr(Entry, key) for key in _SOURCE_IDS if key != "opening_balance_id"),
        Line.id.label("line_id"), Line.line_no, Line.account_id, Line.debit, Line.credit,
        Account.code, Account.account_type, original_line.id.label("matched_line"),
        Sale.invoice_fulfillment_allocation_id.label("sale_allocation"),
        Sale.recognized_gross_amount.label("sale_gross"), Sale.recognized_tax_amount.label("sale_vat"),
        Sale.currency_code.label("sale_currency"),
        Tax.invoice_fulfillment_allocation_id.label("tax_allocation"),
        Bridge.invoice_fulfillment_allocation_id.label("bridge_allocation"),
        Return.returned_gross_amount.label("return_gross"), Return.returned_tax_amount.label("return_vat"),
        Return.currency_code.label("return_currency"),
        Correction.sales_return_recognition_event_id.label("corrected_return"),
    ).select_from(Entry).outerjoin(Line, Line.journal_entry_id == Entry.id).outerjoin(
        Account, and_(Account.id == Line.account_id, Account.company_id == Entry.company_id)
    ).outerjoin(original, and_(
        original.id == Entry.reversal_of_id, original.company_id == Entry.company_id,
        original.status == JournalEntryStatus.REVERSED, original.reversal_of_id.is_(None),
    )).outerjoin(original_line, and_(
        original_line.journal_entry_id == original.id, original_line.line_no == Line.line_no,
        original_line.account_id == Line.account_id, original_line.credit == Line.debit,
        original_line.debit == Line.credit,
    ))
    for model, source in (
        (Sale, Entry.sales_recognition_event_id), (Tax, Entry.tax_recognition_event_id),
        (Bridge, Entry.vat_advance_bridge_event_id), (Return, Entry.sales_return_recognition_event_id),
        (Correction, Entry.tax_invoice_correction_line_id),
    ):
        stmt = stmt.outerjoin(model, and_(model.id == source, model.company_id == Entry.company_id))
    return stmt.where(
        Entry.company_id == company_id, Entry.entry_date.between(start, end),
        Entry.status.in_(REPORTABLE_STATUSES), Entry.year_end_closing_id.is_(None),
    ).order_by(Entry.entry_date, Entry.id, Line.line_no, Line.id)


def _vat_check(row, net_income, pending, warnings):
    """Reconcile the known VAT content of posted commercial events per source."""
    sign = -1 if row.reversal_of_id is not None else 1
    if row.sales_recognition_event_id is not None:
        if (row.sale_allocation is None or row.sale_currency != "UAH"
                or net_income != row.sale_gross * sign):
            warnings.add(f"Продаж не відповідає проводці №{row.id}.")
        else:
            pending["sale", row.sale_allocation] += row.sale_vat * sign
    elif row.sales_return_recognition_event_id is not None:
        if row.return_currency != "UAH" or net_income != -row.return_gross * sign:
            warnings.add(f"Повернення не відповідає проводці №{row.id}.")
        else:
            pending["return", row.sales_return_recognition_event_id] -= row.return_vat * sign
    elif row.corrected_return is not None:
        pending["return", row.corrected_return] += net_income
    elif net_income and (row.tax_allocation is not None or row.bridge_allocation is not None):
        pending["sale", row.tax_allocation or row.bridge_allocation] += net_income


def _summarize(rows):
    totals = {"income": ZERO, "expenses": ZERO}
    pending, allocations = defaultdict(Decimal), defaultdict(Decimal)
    lines, warnings = [], set()
    for entry_id, group in groupby(rows, key=lambda row: row.id):
        items = list(group)
        first = items[0]
        if (not first.posted_at or any(not row.code or not row.debit.is_finite()
                                       or not row.credit.is_finite() for row in items)
                or sum((row.debit - row.credit for row in items), ZERO) != ZERO):
            warnings.add(f"Перевірте рахунки, суми та проведення запису №{entry_id}.")
            continue
        if ((first.status == JournalEntryStatus.REVERSED and not first.paired)
                or (first.reversal_of_id is not None and any(not row.matched_line for row in items))):
            warnings.add(f"Не підтверджено зв’язок сторно для проводки №{entry_id}.")
            continue
        if first.opening_balance_id is not None:
            if any(row.account_type in {"income", "expense"} for row in items):
                warnings.add(f"Перевірте початкові обороти доходів і витрат у записі №{entry_id}.")
            continue
        if any(row.code.startswith("79") for row in items):
            warnings.add(f"Перевірте ручне перенесення на фінансовий результат у проводці №{entry_id}.")
            continue
        sources = {key: first._mapping[key] for key in _SOURCE_IDS if first._mapping[key] is not None}
        net_income = ZERO
        for row in items:
            kind = _classify(row.code, row.account_type)
            if kind is None:
                continue
            if kind == "unsupported":
                warnings.add(f"Перевірте класифікацію рахунку {row.code} у проводці №{entry_id}.")
                continue
            amount = row.debit - row.credit
            if kind == "allocation":
                allocations[row.code] += amount
                continue
            if kind == "income":
                amount = -amount
                net_income += amount
            totals[kind] += amount
            lines.append(dict(journal_entry_id=entry_id, journal_line_id=row.line_id,
                              entry_date=row.entry_date.isoformat(), reversal_of_id=row.reversal_of_id,
                              line_no=row.line_no, account_id=row.account_id, account_code=row.code,
                              debit=format(row.debit, ".2f"), credit=format(row.credit, ".2f"),
                              kind=kind, amount=format(amount, ".2f"), sources=sources))
        _vat_check(first, net_income, pending, warnings)
    for code, residual in allocations.items():
        if residual:
            warnings.add(f"Звірте розподіл витрат за рахунком {code} за період.")
    for (kind, key), residual in pending.items():
        if residual:
            source = "поставки" if kind == "sale" else "повернення"
            warnings.add(f"Звірте ПДВ і виручку за джерелом {source} №{key}.")
    return dict(**totals, lines=lines, warnings=sorted(warnings))


async def read_profit_ledger(db: AsyncSession, *, company_id: int, start: date, end: date) -> dict:
    """Inclusive dates. A result containing warnings must not be used for posting."""
    if start > end:
        raise ValueError("Invalid profit ledger date range")
    with db.no_autoflush:
        chart = await db.scalar(select(Company.chart_of_accounts_template).where(Company.id == company_id))
        if chart != "general_291":
            return dict(income=ZERO, expenses=ZERO, lines=[],
                        warnings=["Для цього розрахунку потрібен загальний план рахунків № 291."])
        return _summarize(await db.execute(_movements(company_id, start, end)))


async def read_current_tax(db, *, company_id, start, end):
    """YTD accruals only. Payments and non-income taxes on 641 do not accrue profit tax."""
    rows = await db.execute(_movements(company_id, start, end))
    ids, total = [], ZERO
    for entry_id, group in groupby(rows, key=lambda row: row.id):
        items = list(group)
        taxes = [row for row in items if (row.code or "").startswith("98")]
        if not taxes:
            continue
        counterpart = [row for row in items if row.code == "641"]
        if (len(items) != 2 or len(taxes) != 1 or len(counterpart) != 1
                or taxes[0].code != "98" or taxes[0].account_type != "expense"
                or counterpart[0].account_type != "liability"
                or taxes[0].credit != counterpart[0].debit or taxes[0].debit != counterpart[0].credit
                or any(row.opening_balance_id or not row.posted_at for row in items)):
            return None
        total += taxes[0].debit - taxes[0].credit
        ids.append(entry_id)
    return total, ids

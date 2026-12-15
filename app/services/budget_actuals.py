"""One read of the company's posted UAH ledger, split by accounting month."""
from calendar import monthrange
from collections import defaultdict
from datetime import date
from decimal import Context, Decimal, InvalidOperation, localcontext
from itertools import groupby

from sqlalchemy import and_, extract, func, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from app.models.accounting_period import AccountingPeriod as Period
from app.models.company import Company
from app.models.fx import FxEvent
from app.models.journal_entry import JournalEntry as Entry, JournalEntryStatus
# Register the complete foreign-key chain also in metadata-only isolated schemas.
from app.models.payroll_severance_correction_case import PayrollSeveranceCorrectionCase  # noqa: F401
from app.models.payroll_severance_financial_proposal import PayrollSeveranceFinancialProposal  # noqa: F401
from app.models.payroll_severance_adjustment_journal import PayrollSeveranceAdjustmentJournal as Adjustment
from app.services.management_ledger import ManagementLedgerError, _reconcile, _statement, _validate


_METRICS = ("sales", "purchases", "payroll", "opex", "capex", "cash_in", "cash_out")
_CASH = ("30", "31")
_SETTLEMENT = ("63", "371", "372", "685") + _CASH
_TYPES = {
    "asset": ("15", "20", "22", "28", "30", "31", "333", "371", "372", "378"),
    "liability": ("63", "64", "65", "66", "685"),
    "expense": ("92", "93", "94"),
    "income": ("70",),
}


def _query(company_id, start, end):
    # Severance differences use an independent journal link, including on reversal.
    linked = select(Adjustment.id).where(
        Adjustment.company_id == Entry.company_id,
        Adjustment.journal_entry_id == func.coalesce(Entry.reversal_of_id, Entry.id),
    ).correlate(Entry).exists()
    # Both joins are company-scoped and at most 1:1, including next-period reversals.
    original = aliased(FxEvent)
    return (_statement(company_id, start, end)
            .outerjoin(FxEvent, and_(FxEvent.company_id == Entry.company_id, FxEvent.journal_id == Entry.id))
            .outerjoin(original, and_(original.company_id == Entry.company_id, original.id == FxEvent.reversal_of))
            .add_columns(linked.label("severance"), func.coalesce(original.kind, FxEvent.kind).label("fx_kind"),
                         FxEvent.payload["cash_effect"].astext.label("fx_adjustment"),
                         FxEvent.payload["uah"].astext.label("fx_uah")))


def _net(lines):
    return sum((r.debit - r.credit for r in lines), Decimal("0.00"))


def _money(amount):
    return format(amount or Decimal(0), ".2f")


def _pick(lines, prefixes):
    return [r for r in lines if r.code.startswith(prefixes)]


def _purchases(items, warn):
    head = items[0]
    if (head.purchase_value_correction_fifo_impact_event_id is not None
            or head.purchase_value_correction_ma_replay_event_id is not None):
        # The stock may already have been issued. The typed net adjustment still
        # changes purchase cost, even when the destination is cost of sales.
        supplier = _pick(items, "63")
        if len(items) != 2 or len(supplier) != 1:
            raise ManagementLedgerError("Перевірте кореспонденцію зміни ціни закупівлі.")
        return -_net(supplier), supplier
    stock = [r for r in _pick(items, ("20", "22", "28")) if not r.code.startswith(("285", "286"))]
    selected = []
    for debit in (True, False):
        group = [r for r in stock if bool(r.debit) == debit]
        if not group:
            continue
        opposite = [r for r in items if bool(r.debit) != debit]
        settlement = _pick(opposite, _SETTLEMENT)
        if settlement and len(settlement) == len(opposite):
            selected.extend(group)
        elif settlement:
            warn("Звірте змішані джерела закупівлі запасів")
    return _net(selected), selected


def _payroll(items, warn):
    head = items[0]
    if head.payroll_calculation_id is not None or head.severance:
        # 66 is net. A legacy tax leaf 64 and split 641/642 are mutually exclusive.
        # Both expenses and employer USC can use 92. A debit-92 sum is not gross.
        codes = {r.code for r in items}
        if (codes - {"92", "94", "378", "66", "64", "641", "642", "65"}
                or ("64" in codes and codes.intersection({"641", "642"}))):
            raise ManagementLedgerError("Перевірте рахунки зарплатного нарахування.")
        selected = _pick(items, ("66", "64"))
        return -_net(selected), selected
    wages = [r for r in items if r.code == "66" or r.code.startswith("661")]
    if not wages or not _pick(items, ("15", "23", "47", "81", "91", "92", "93", "94")):
        return Decimal(0), []
    # Direct accrual or its signed correction. Payments, advances, deductions and
    # employer contributions on their own must never increase gross earnings.
    if any(not r.code.startswith(("15", "23", "47", "81", "91", "92", "93", "94", "64", "65", "661"))
           and r.code != "66" for r in items):
        warn("Звірте змішану проводку зарплати")
        return Decimal(0), []
    taxes = _pick(items, "64")
    if taxes:
        # Without a payroll link 64 can be an unrelated tax. Only accept
        # exact internal withholdings (Dr 66 Cr 64) in a gross accrual.
        sign = -1 if head.reversal_of_id is not None else 1
        withheld = [r for r in wages if sign * _net([r]) > 0]
        if (not withheld or any(sign * _net([r]) >= 0 for r in taxes)
                or _net(withheld) != -_net(taxes)):
            warn("Уточніть зв’язок податків із нарахуванням зарплати")
            return Decimal(0), []
    selected = wages + taxes
    return -_net(selected), selected


def _capex(items, warn):
    assets = _pick(items, "15")
    other = [r for r in items if not r.code.startswith("15")]
    if not assets or not other:
        return Decimal(0), []
    sign = -1 if items[0].reversal_of_id is not None else 1
    amount = _net(assets)
    # A separate VAT line on the same side as the addition (or credit)
    # does not form part of 15. Never infer capital cost from a tax total.
    other = [r for r in other if not (r.code.startswith("64") and _net([r]) * amount > 0)]
    if not other or all(r.code.startswith("64") for r in other) or (
            any(r.debit for r in other) and any(r.credit for r in other)):
        warn("Звірте змішаний рух капітальних інвестицій")
        return Decimal(0), []
    # Commissioning (Dr 10/11/12 Cr 15), its reversal and other disposals
    # do not change the acquisition budget. A supplier credit reduces it.
    if sign * amount > 0 or all(r.code.startswith(_SETTLEMENT + ("64",)) for r in other):
        return amount, assets
    return Decimal(0), []


def _settlement_line(items, balances):
    # fx_calculation.settle appends the payment pair after any remeasurement.
    # The reversal swaps sides and retains line numbers. Cite only the payment.
    head = items[0]
    try:
        adjustment = Decimal(head.fx_adjustment)
        expected = Decimal(head.fx_uah)
    except (InvalidOperation, TypeError, ValueError) as exc:
        raise ManagementLedgerError("Немає однозначного поділу валютного платежу.") from exc
    pair = items[-2:]
    payment = _pick(pair, _CASH)
    if (not adjustment.is_finite() or not expected.is_finite() or expected <= 0
            or len({r.account_id for r in balances}) != 1 or len(payment) != 1
            or not any(r.code in ("362", "632") for r in pair) or _net(pair)
            or abs(_net(payment)) != expected or _net(balances) - _net(payment) != adjustment):
        raise ManagementLedgerError("Сума валютного платежу не збігається з журналом.")
    return payment


def _cash(items, warn):
    balances = _pick(items, _CASH)
    if items[0].fx_kind == "settle":
        balances = _settlement_line(items, balances)
    elif not balances or items[0].fx_kind == "revalue":
        # A single valuation can also adjust 362/632 for open debts.
        return
    else:
        external = [r for r in items if not r.code.startswith(_CASH + ("333",))]
        # Internal transfers, FX exchanges and remeasurement are not external flows.
        transit = _pick(items, "333")
        if not external or (not transit and all(r.code.startswith(("714", "945", "711", "942"))
                                                for r in external)):
            return
        if transit or (any(r.debit for r in balances) and any(r.credit for r in balances)
                       and any(r.debit for r in external) and any(r.credit for r in external)):
            warn("Розмежуйте зовнішні платежі та внутрішні перекази")
            return
    net = _net(balances)
    # Reversing an inflow reduces inflows in the reversal month. It does not
    # constitute an outgoing payment, even if the original is from another year.
    if (net > 0) == (items[0].reversal_of_id is None):
        yield "cash_in", net, balances
    else:
        yield "cash_out", -net, balances


def _turnovers(items, pending, warn):
    head = items[0]
    for row in items:
        if any(row.code.startswith(prefixes) and row.account_type != kind
               for kind, prefixes in _TYPES.items()):
            raise ManagementLedgerError("Перевірте вид рахунку для порівняння з бюджетом.")
    if head.opening_balance_id is not None:
        if any(r.account_type in {"income", "expense"} for r in items):
            warn("Звірте перенесення початкових залишків")
        return
    if _pick(items, "79"):
        warn("Звірте ручне закриття через рахунок 79")
        return
    if _pick(items, "705"):
        warn("Звірте операції за межами підтримуваних продажів")
        return
    revenue = _pick(items, "70")
    _reconcile(head, -_net(revenue), pending)
    yield "sales", -_net(revenue), revenue
    overhead = _pick(items, ("92", "93", "94"))
    yield "opex", _net(overhead), overhead
    yield "purchases", *_purchases(items, warn)
    yield "payroll", *_payroll(items, warn)
    yield "capex", *_capex(items, warn)
    yield from _cash(items, warn)


def _project(rows, year, through, periods, drafts):
    warnings = defaultdict(set)
    totals = {m: dict.fromkeys(_METRICS, Decimal(0)) for m in range(1, through + 1)}
    pending = defaultdict(lambda: defaultdict(Decimal))
    sources = []
    for month in totals:
        if periods.get(month) != (date(year, month, 1), date(year, month, monthrange(year, month)[1])):
            warnings[month].add("Відсутній повний обліковий період.")
        if drafts.get(month):
            warnings[month].add(f"Непроведені записи пропущено. Кількість — {drafts[month]}.")
    for entry_id, group in groupby(rows, key=lambda row: row.id):
        items = list(group)
        _validate(items)
        head = items[0]
        month = head.entry_date.month

        def warn(message):
            warnings[month].add(f"{message} у записі №{entry_id}.")

        for key, amount, selected in _turnovers(items, pending[month], warn):
            if not amount:
                continue
            totals[month][key] += amount
            sources.append(dict(month=month, entry_date=head.entry_date.isoformat(), journal_entry_id=entry_id,
                                reversal_of_id=head.reversal_of_id, metric=key, amount=_money(amount),
                                journal_line_ids=[r.line_id for r in selected],
                                account_codes=[r.code for r in selected]))
    months, notes = [], []
    for month, values in totals.items():
        if any(pending[month].values()):
            warnings[month].add("Звірте ПДВ за окремими поставками та поверненнями.")
        issues = [f"{month:02d}.{year} — {message}" for message in sorted(warnings[month])]
        notes.extend(issues)
        months.append(dict(month=month, available=not issues, warnings=issues,
                           **{key: _money(value) for key, value in values.items()}))
    return dict(months=months, warnings=notes, sources=sources)


async def read_actuals(db: AsyncSession, company_id: int, year: int, through: int) -> dict:
    """Posted turnover from January through the given month in one authorized snapshot."""
    if (type(company_id) is not int or company_id < 1 or type(year) is not int or not 1 <= year <= 9999
            or type(through) is not int or not 1 <= through <= 12):
        raise ManagementLedgerError("Перевірте підприємство та місяці для порівняння з бюджетом.")
    start, end = date(year, 1, 1), date(year, through, monthrange(year, through)[1])
    with db.no_autoflush:
        chart = await db.scalar(select(Company.chart_of_accounts_template).where(
            Company.id == company_id, Company.is_active.is_(True)))
        if chart != "general_291":
            raise ManagementLedgerError("Потрібне активне підприємство із загальним планом рахунків № 291.")
        periods = {m: (first, last) for m, first, last in await db.execute(select(
            Period.month, Period.start_date, Period.end_date).where(
            Period.company_id == company_id, Period.year == year, Period.month <= through))}
        month_no = extract("month", Entry.entry_date)
        drafts = {int(m): n for m, n in await db.execute(select(month_no, func.count()).where(
            Entry.company_id == company_id, Entry.entry_date.between(start, end),
            Entry.status == JournalEntryStatus.DRAFT).group_by(month_no))}
        rows = await db.execute(_query(company_id, start, end))
        with localcontext(Context(prec=48)):
            return _project(rows, year, through, periods, drafts)

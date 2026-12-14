"""Scoped, read-only cash position and statement control. Never posts or matches."""
from collections import Counter, defaultdict
from datetime import date
from decimal import Decimal, localcontext, Context

from sqlalchemy import and_, select

from app.models.account import Account
from app.models.bank_account import BankAccount
from app.models.bank_statement import BankStatement as Statement
from app.models.bank_statement_line import BankStatementLine as BankLine
from app.models.bank_statement_reconciliation import (
    BankStatementReconciliation as Event,
    BankStatementReconciliationActiveLink as Link,
)
from app.models.cash_desk import CashDesk
from app.models.company import Company
from app.models.fx import FxEvent
from app.models.journal_entry import JournalEntry as Entry
from app.models.journal_entry_line import JournalEntryLine as Leg
from app.models.payment import Payment
from app.models.payroll_advance import PayrollAdvance
from app.models.payroll_bank_batch import PayrollBankBatch, PayrollBankBatchAllocation
from app.models.payroll_deduction_execution import PayrollRecipientRemittance
from app.models.payroll_disbursement import PayrollDisbursement
from app.models.payroll_insurance_funding import PayrollInsuranceFunding
from app.services.cash_physical_chronology_service import calculate_cash_chronology
from app.services.cash_physical_event_reader import read_physical_cash_events
from app.services.cash_physical_opening_adapter import load_reviewed_cash_opening
from app.services.management_analysis import ManagementError


ZERO = Decimal("0.00")
_TARGETS = ("payment_id", "payroll_disbursement_id", "payroll_advance_id", "payroll_bank_batch_id")


def _amount(value):
    if not value.is_finite() or value != value.quantize(Decimal("0.01")):
        raise ManagementError("Перевірте точність сум за рахунком.")
    return value


def _money(value):
    return None if value is None else format(_amount(value) or ZERO, ".2f")


def _signed(p):
    return _amount(p.amount) if p.direction == "incoming" else -_amount(p.amount)


def _target(row):
    values = [(key, getattr(row, key)) for key in _TARGETS if getattr(row, key) is not None]
    return values[0] if len(values) == 1 else None


def _live_event(records, link):
    """Both the projection and the append-only matching history must agree."""
    originals = {e.id: e for e in records if e.reversal_of_id is None}
    for reversal in records:
        if reversal.reversal_of_id is None:
            continue
        old = originals.pop(reversal.reversal_of_id, None)
        if (not old or _target(old) != _target(reversal) or old.currency_code != reversal.currency_code
                or old.matched_amount != reversal.matched_amount):
            return None, False
    if not link:
        return None, not originals
    event = originals.get(link.reconciliation_id)
    if (len(originals) != 1 or not event or not _target(event) or _target(link) != _target(event)
            or event.currency_code != "UAH" or _amount(event.matched_amount) <= 0):
        return None, False
    return event, True


def _resource_errors(item, kind, shared, restricted):
    warnings = []
    code = item.account_code or ""
    if (not item.account_active or not item.is_postable or item.account_type != "asset"
            or item.normal_balance not in ("debit", "debit_credit")):
        warnings.append("Перевірте зв’язок з активним рахунком обліку коштів.")
    if shared:
        warnings.append("Кілька джерел мають спільний рахунок обліку. Залишок не розподілено.")
    if kind == "cash" and code != "30" and not code.startswith("301"):
        warnings.append("Для гривневої каси перевірте рахунок 30 або 301.")
    if kind == "bank":
        if restricted:
            warnings.append("На цей рахунок надходило страхове фінансування. Виключено з вільних коштів.")
        if code != "31" and not code.startswith(("311", "313")):
            warnings.append("Перевірте валюту й призначення банківського рахунку.")
    return warnings


async def _cash(db, company_id, desk_id, as_of, legs):
    scope = dict(company_id=company_id, cash_desk_id=desk_id)
    try:
        opening = await load_reviewed_cash_opening(db, **scope, as_of_date=as_of)
        movements = await read_physical_cash_events(
            db, **scope, currency_code="UAH", effective_date=opening.effective_date)
        dated = tuple(m for m in movements if m.event_date <= as_of)
        checked = calculate_cash_chronology(opening=opening, movements=dated)
    except ValueError:
        return None, ["Звірте погоджений початковий залишок каси та хронологію проведених рухів."]
    # A missing baseline journal is not a second deposit. Reject unexplained
    # entries even if they happen to cancel each other in the final balance.
    events = {m.source_id for m in dated}
    if any(r.id not in events and r.opening_balance_id is None for r in legs):
        return None, ["Є рухи каси без підтверджених касових подій."]
    if sum((r.debit - r.credit for r in legs), ZERO) != checked.closing_balance:
        return None, ["Залишок за касовими подіями відрізняється від Головної книги."]
    return checked.closing_balance, []


async def _inventory(db, company_id):
    catalog = []
    for model, kind in ((BankAccount, "bank"), (CashDesk, "cash")):
        rows = await db.execute(select(
            model.id, model.name, model.is_active, model.currency_code, model.accounting_account_id,
            Account.code.label("account_code"), Account.is_active.label("account_active"),
            Account.account_type, Account.normal_balance, Account.is_postable,
        ).outerjoin(Account, and_(model.accounting_account_id == Account.id,
                                   model.company_id == Account.company_id))
          .where(model.company_id == company_id).order_by(model.id))
        catalog.extend((kind, row) for row in rows)
    return catalog


async def _money_legs(db, company_id, as_of, account_ids):
    result = defaultdict(list)
    if not account_ids:
        return result
    rows = await db.execute(select(
        Entry.id, Entry.entry_date, Entry.payment_id, Entry.opening_balance_id,
        Entry.payroll_disbursement_id, Entry.payroll_advance_id, Entry.reversal_of_id, Entry.status,
        Entry.posted_at, Leg.account_id, Leg.debit, Leg.credit,
    ).join(Leg, Leg.journal_entry_id == Entry.id).where(
        Entry.company_id == company_id, Entry.status.in_(("posted", "reversed")),
        Entry.entry_date <= as_of, Leg.account_id.in_(account_ids),
    ).order_by(Entry.entry_date, Entry.id, Leg.id))
    for row in rows:
        if (not row.posted_at or not (_amount(row.debit) > 0 == _amount(row.credit)
                                      or _amount(row.credit) > 0 == _amount(row.debit))):
            raise ManagementError("Перевірте проведення за грошовими рахунками.")
        result[row.account_id].append(row)
    return result


async def _statement_rows(db, cid, as_of, bank_ids):
    return (await db.execute(select(
        BankLine.id, BankLine.transaction_date, BankLine.value_date, BankLine.amount,
        BankLine.bank_account_id, BankLine.currency_code,
        Statement.id.label("statement_id"), Statement.period_start, Statement.period_end,
    ).outerjoin(Statement, and_(Statement.id == BankLine.bank_statement_id,
                               Statement.company_id == cid, Statement.bank_account_id == BankLine.bank_account_id))
      .where(BankLine.company_id == cid, BankLine.bank_account_id.in_(list(bank_ids)),
             BankLine.transaction_date <= as_of).order_by(BankLine.transaction_date, BankLine.id))).all()


async def _targets(db, cid, as_of, bank_ids, legs, links):
    """Only monetary identities are needed. Never project a worker or counterparty."""
    payments = (await db.execute(select(Payment.id, Payment.bank_account_id, Payment.direction,
        Payment.payment_date, Payment.amount, Payment.currency_code).where(
        Payment.company_id == cid, Payment.status == "confirmed", Payment.payment_date <= as_of,
        Payment.bank_account_id.in_(list(bank_ids))).order_by(Payment.payment_date, Payment.id))).all()
    # Each active link must have a matching posted money leg. A bank statement
    # link on its own does not prove a posted payment or a remaining balance.
    posted = defaultdict(list)
    journals = {}
    for bank_id, account_id in bank_ids.items():
        for leg in legs[account_id]:
            if leg.reversal_of_id or leg.status != "posted":
                continue
            journals[leg.id] = (bank_id, leg.entry_date, leg.credit - leg.debit)
            for key in _TARGETS[:3]:
                identity = getattr(leg, key)
                if identity is not None:
                    posted[key, identity].append((bank_id, leg.entry_date, leg.debit - leg.credit, leg.id))
    targets = {}
    for p in payments:
        if p.currency_code == "UAH" and _amount(p.amount) > 0:
            targets["payment_id", p.id] = (p.bank_account_id, p.payment_date, _signed(p))
    for key, model, amount in (
        ("payroll_disbursement_id", PayrollDisbursement, PayrollDisbursement.amount),
        ("payroll_advance_id", PayrollAdvance, PayrollAdvance.paid_amount),
    ):
        ids = {getattr(link, key) for link in links if getattr(link, key)}
        if not ids:
            continue
        query = select(model.id, model.bank_account_id, model.payment_date, amount.label("amount")).where(
            model.company_id == cid, model.id.in_(ids), model.currency_code == "UAH",
            model.payment_date <= as_of, model.bank_account_id.in_(list(bank_ids)))
        if model is PayrollDisbursement:
            query = query.where(model.cancelled_at.is_(None), model.cash_desk_id.is_(None))
        for p in await db.execute(query):
            targets[key, p.id] = (p.bank_account_id, p.payment_date, -_amount(p.amount))

    batches = {link.payroll_bank_batch_id for link in links if link.payroll_bank_batch_id}
    if batches:
        batch, allocation, payout = PayrollBankBatch, PayrollBankBatchAllocation, PayrollDisbursement
        query = select(batch.id, batch.bank_statement_line_id, batch.amount.label("total"),
            allocation.payroll_disbursement_id.label("payout_id"), allocation.journal_entry_id,
            allocation.amount, payout.bank_account_id, payout.payment_date, payout.amount.label("paid"),
            payout.cancelled_at, payout.currency_code).join_from(batch, allocation, and_(
            allocation.batch_id == batch.id, allocation.company_id == cid)).join(payout, and_(
            payout.id == allocation.payroll_disbursement_id, payout.company_id == cid)).where(
            batch.company_id == cid, batch.id.in_(batches), batch.currency_code == "UAH")
        grouped = defaultdict(list)
        for row in await db.execute(query):
            grouped[row.id].append(row)
        for link in links:
            items = grouped.get(link.payroll_bank_batch_id)
            if not items:
                continue
            head = items[0]
            if (head.bank_statement_line_id == link.bank_statement_line_id
                    and head.total == sum((r.amount for r in items), ZERO) and all(
                        r.amount == r.paid and not r.cancelled_at and r.currency_code == "UAH"
                        and r.bank_account_id == head.bank_account_id and r.payment_date <= as_of
                        and posted["payroll_disbursement_id", r.payout_id] == [
                            (r.bank_account_id, r.payment_date, -r.amount, r.journal_entry_id)] for r in items)):
                targets["payroll_bank_batch_id", head.id] = (head.bank_account_id, None, -head.total)
    return targets, posted, journals


def _valid_posting(target, expected, posted):
    return len(posted[target]) == 1 and posted[target][0][:3] == expected


def _control(rows, events, links, recipients, targets, posted, journals):
    """Match current evidence once. Partial links consume only their actual amount."""
    live, linked, result = {}, defaultdict(Decimal), []
    for row in rows:
        event, consistent = _live_event(events.get(row.id, ()), links.get(row.id))
        live[row.id] = (event, consistent)
        if event:
            linked[_target(event)] += event.matched_amount

    settled = defaultdict(Decimal)
    for row in rows:
        event, consistent = live[row.id]
        remittance = recipients.get(row.id)
        amount = _amount(row.amount)
        item = dict(id=row.id, bank_account_id=row.bank_account_id, date=row.transaction_date.isoformat(),
                    amount=_money(amount), status="conflict", candidate_ids=[], payment_id=None,
                    unmatched_amount=_money(amount), warnings=[])
        result.append(item)
        if (not consistent or not row.statement_id or not amount or row.currency_code != "UAH"
                or (row.period_start and row.period_start > row.transaction_date)
                or (row.period_end and row.period_end < row.transaction_date)):
            item["warnings"].append("Перевірте виписку, валюту та історію звірки.")
            continue
        if remittance:
            if (not event and -remittance.amount == amount
                    and journals.get(remittance.journal_entry_id) == (row.bank_account_id,
                                                                     row.transaction_date, -amount)):
                item.update(status="payroll", unmatched_amount="0.00")
            else:
                item["warnings"].append("Перевірте перерахування утримань.")
            continue
        if not event:
            item["status"] = "reversed" if events.get(row.id) else "unmatched"
            continue

        key = _target(event)
        target = targets.get(key)
        item["payment_id"] = event.payment_id
        if (not target or row.bank_account_id != target[0] or amount * target[2] <= 0
                or event.matched_amount > abs(amount) or linked[key] > abs(target[2])
                or (key[0] == "payroll_bank_batch_id" and event.matched_amount != abs(target[2]))):
            item["warnings"].append("Не збігаються рахунок, напрям або сума звіреного платежу.")
            continue
        if key[0] != "payroll_bank_batch_id" and not _valid_posting(key, target, posted):
            item["warnings"].append("Не підтверджено відповідну грошову проводку.")
            continue
        if target[1] and target[1] not in (row.transaction_date, row.value_date):
            item["warnings"].append("Дата проведення платежу відрізняється від дат виписки.")
        residual = amount - event.matched_amount.copy_sign(amount)
        settled[key] += event.matched_amount
        item["unmatched_amount"] = _money(residual)
        item["status"] = "partial" if residual else "matched" if event.payment_id else "payroll"

    unmatched, candidates = [], defaultdict(list)
    amounts, days = set(), set()
    for key, expected in targets.items():
        if key[0] != "payment_id":
            continue
        bank_id, when, full = expected
        left = full - settled[key].copy_sign(full)
        if not left:
            continue
        unmatched.append(dict(id=key[1], bank_account_id=bank_id, date=when.isoformat(),
                              amount=_money(full), unmatched_amount=_money(left),
                              posted=_valid_posting(key, expected, posted)))
        if linked[key] != settled[key] or not _valid_posting(key, expected, posted):
            continue  # inconsistent or conflicting active link
        candidates[bank_id, when, left].append(key[1])
        amounts.add((bank_id, left))
        days.add((bank_id, when, left > 0))

    # Multiple lines can compete for the same payment. None should look unique.
    seen = Counter()
    for row, item in zip(rows, result, strict=True):
        if item["status"] not in ("unmatched", "reversed"):
            continue
        dates = {d for d in (row.transaction_date, row.value_date) if d}
        ids = sorted({pid for d in dates for pid in candidates.get((row.bank_account_id, d, row.amount), ())})
        item["candidate_ids"] = ids
        seen.update(ids)
        if not ids:
            if (row.bank_account_id, row.amount) in amounts:
                item["warnings"].append("Є така сума з іншою датою платежу.")
            elif any((row.bank_account_id, d, row.amount > 0) in days for d in dates):
                item["warnings"].append("Є платежі на цю дату, сума відрізняється.")
    for item in result:
        ids = item["candidate_ids"]
        if ids and item["status"] == "unmatched":
            item["status"] = "candidate" if len(ids) == 1 and seen[ids[0]] == 1 else "ambiguous"
    count = sum(item["status"] in ("matched", "payroll") for item in result)
    return dict(lines=result, unmatched_payments=unmatched, matched_count=count, unresolved_count=len(result)-count)


async def _reconciliation(db, cid, as_of, bank_ids, legs):
    rows = await _statement_rows(db, cid, as_of, bank_ids)
    events, links, recipients = defaultdict(list), {}, {}
    if rows:
        # Keep scoping in SQL rather than passing a potentially very large list of statement ids.
        ids = select(BankLine.id).where(BankLine.company_id == cid,
            BankLine.transaction_date <= as_of, BankLine.bank_account_id.in_(list(bank_ids)))
        for event in await db.scalars(select(Event).where(
                Event.company_id == cid, Event.bank_statement_line_id.in_(ids))):
            events[event.bank_statement_line_id].append(event)
        for link in await db.scalars(select(Link).where(Link.company_id == cid,
                                                       Link.bank_statement_line_id.in_(ids))):
            links[link.bank_statement_line_id] = link
        rr = PayrollRecipientRemittance
        for remittance in await db.execute(select(rr.bank_statement_line_id, rr.journal_entry_id, rr.amount)
                .where(rr.company_id == cid, rr.bank_statement_line_id.in_(ids))):
            recipients[remittance.bank_statement_line_id] = remittance
    targets, posted, journals = await _targets(db, cid, as_of, bank_ids, legs, list(links.values()))
    result = _control(rows, events, links, recipients, targets, posted, journals)
    if not rows:
        return result
    reversed_fx = select(FxEvent.reversal_of).where(
        FxEvent.company_id == cid, FxEvent.reversal_of.is_not(None), FxEvent.day <= as_of)
    matched = {e.statement_line_id: e for e in await db.scalars(select(FxEvent).where(
        FxEvent.company_id == cid, FxEvent.statement_line_id.in_(ids),
        FxEvent.day <= as_of, FxEvent.id.not_in(reversed_fx)))}
    for line, item in zip(rows, result["lines"], strict=True):
        claim = matched.get(item["id"])
        if not claim:
            continue
        data = claim.payload
        direction = -1 if data.get("original_kind", claim.kind) == "buy" else 1
        if (item["status"] != "unmatched" or line.bank_account_id != data["uah_bank_id"]
                or str(line.transaction_date) != data["source"]["day"]
                or line.amount != direction * Decimal(data["actual_uah"])):
            item.update(status="conflict", warnings=["Звірте первинний документ обміну валюти."], candidate_ids=[])
        else:
            item.update(status="fx", unmatched_amount="0.00", warnings=[], candidate_ids=[],
                        fx_event_id=claim.matched_event_id or claim.id)
    result["matched_count"] = sum(x["status"] in ("fx", "matched", "payroll") for x in result["lines"])
    result["unresolved_count"] = len(rows) - result["matched_count"]
    return result


async def read_position(db, company_id: int, as_of: date) -> dict:
    """Dated GL position and current reconciliation state for one authorized company."""
    if type(company_id) is not int or company_id <= 0 or type(as_of) is not date:
        raise ManagementError("Перевірте підприємство та дату залишків.")
    with db.no_autoflush, localcontext(Context(prec=48)):
        chart = await db.scalar(select(Company.chart_of_accounts_template).where(
            Company.id == company_id, Company.is_active.is_(True)))
        if chart != "general_291":
            raise ManagementError("Потрібне активне підприємство із загальним планом рахунків № 291.")
        catalog = await _inventory(db, company_id)
        shared = Counter(r.accounting_account_id for kind, r in catalog)
        active = [(kind, r) for kind, r in catalog if r.is_active and r.currency_code == "UAH"]
        insurance = set(await db.scalars(select(PayrollInsuranceFunding.bank_account_id)
            .where(PayrollInsuranceFunding.company_id == company_id).distinct()))
        bank_ids = {r.id: r.accounting_account_id for kind, r in active if kind == "bank"}
        ledger = await _money_legs(db, company_id, as_of, {r.accounting_account_id for kind, r in active})
        audit = await _reconciliation(db, company_id, as_of, bank_ids, ledger)
        pending = {p["bank_account_id"] for p in audit["unmatched_payments"]
                   if not p["posted"] and p["amount"].startswith("-")}
        messages, resources = [], []
        if any(r.is_active and r.currency_code != "UAH" for kind, r in catalog):
            messages.append("Валютні джерела виключено з гривневого залишку.")
        if not active:
            messages.append("Немає активних гривневих рахунків або кас.")
        for kind, r in active:
            legs = ledger[r.accounting_account_id]
            notes = _resource_errors(r, kind, shared[r.accounting_account_id] > 1, r.id in insurance)
            balance = None
            if not notes:
                if kind == "cash":
                    balance, notes = await _cash(db, company_id, r.id, as_of, legs)
                elif not legs:
                    notes.append("Немає проведених сум на вибрану дату. Перевірте початковий залишок.")
                else:
                    balance = sum((_amount(x.debit) - _amount(x.credit) for x in legs), ZERO)
                    if r.id in pending:
                        notes.append("Є підтверджені виплати без відповідних проведень на цьому рахунку.")
                    if balance < 0:
                        notes.append("Від’ємний залишок потребує звірки.")
            resources.append(dict(kind=kind, id=r.id, name=r.name, account_code=r.account_code,
                currency="UAH", balance=_money(balance), blocked=bool(notes), warnings=notes))
        return dict(as_of=as_of.isoformat(), resources=resources, warnings=messages, reconciliation=audit)

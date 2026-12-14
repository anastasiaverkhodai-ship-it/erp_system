"""Preview, revalidate and post exact-date operating FX transactions."""
from datetime import date
from decimal import Decimal as D, localcontext

from sqlalchemy import func, select

from app.models.fx import FxEvent
from app.models.bank_account import BankAccount
from app.models.journal_entry import JournalEntry, JournalEntryStatus
from app.models.journal_entry_line import JournalEntryLine
from app.schemas.treasury import Horizon
from app.services import fx_rates
from app.services.accounting_period_service import ensure_period_open
from app.services.accounting_posting import post_journal_entry
from app.services.accounting_reversal import reverse_journal_entry
from app.services.fx_calculation import Calculation, Position, ZERO, money, quote, reverse_result
from app.services.fx_register import CASH, CREATE, MANAGE, REVERSE, register, snapshot
from app.services.management import fingerprint
from app.services.management_analysis import ManagementError
from app.services.treasury import READ, _entries, today
from app.services.treasury_forecast import project
from app.services.treasury_sources import read_position
from app.services.treasury_forecast import require_funds


FIRST_DAY = date(2024, 11, 5)


async def rate_for(db, cid, code, day):
    saved = await db.scalar(select(FxEvent).where(
        FxEvent.company_id == cid, FxEvent.day == day, FxEvent.code == code,
        FxEvent.kind.not_in(("reverse", "match"))).order_by(FxEvent.sequence_no).limit(1))
    if saved:
        evidence = saved.payload["source"]
        rate = fx_rates.parse_rate(code, day, evidence["raw"])
        if snapshot(rate) != evidence:
            raise ManagementError("Перевірте походження збереженого курсу.")
        return rate
    return await fx_rates.fetch_rate(code, day)


async def convert(db, access, data):
    access.check(*READ)
    rates, urls = {"UAH": D(1)}, []
    for code in (data.source, data.target):
        if code not in rates:
            item = await rate_for(db, access.company.id, code, data.day)
            urls.append(item.url)
            rates[code] = item.rate
    return dict(day=data.day.isoformat(), source=data.source, target=data.target,
                amount=money(data.amount), result=quote(data.amount, data.source, data.target, data.day, rates),
                source_rate=str(rates[data.source]), target_rate=str(rates[data.target]), urls=urls)


def authorize(access, kind):
    access.check(*READ, *CREATE)
    if kind in CASH:
        access.check(MANAGE)
    if kind == "reverse":
        access.check(REVERSE)


async def check_outflow(db, access, day, bank, amount, statement=None):
    # Respect the reservations and holds already visible in the UAH treasury.
    if day < today():
        running = ZERO
        changes = await db.execute(select(JournalEntry.entry_date, func.sum(
            JournalEntryLine.debit - JournalEntryLine.credit)).select_from(JournalEntryLine).join(
                JournalEntry, JournalEntry.id == JournalEntryLine.journal_entry_id).join(
                BankAccount, BankAccount.accounting_account_id == JournalEntryLine.account_id).where(
            BankAccount.id == bank, BankAccount.company_id == access.company.id,
            JournalEntry.company_id == access.company.id, JournalEntry.entry_date <= today(),
            JournalEntry.status.in_(("posted", "reversed"))).group_by(
                JournalEntry.entry_date).order_by(JournalEntry.entry_date))
        for when, net in changes:
            running += net
            if when >= day and running < amount:
                raise ManagementError("Списання створить проміжну нестачу гривень за рахунком.")
    for cutoff in sorted({day, today()}):
        position = await read_position(db, access.company.id, cutoff)
        if statement is not None:
            rows = position["reconciliation"]["lines"]
            hit = next((x for x in rows if x["id"] == statement), None)
            if (not hit or hit["status"] != "unmatched" or hit["candidate_ids"] or
                    hit["bank_account_id"] != bank or D(hit["amount"]) != -amount or hit["date"] != day.isoformat()):
                raise ManagementError("Звірте відповідність гривневої виписки обміну.")
            hit["unmatched_amount"] = "0.00"
        status = project(position, await _entries(db, access, cutoff), Horizon(days=1))
        require_funds(status, "bank", bank, money(amount), already_reserved=False)


def request_identity(access, data):
    return fingerprint([access.company.id, access.actor_id, data.model_dump(mode="json", exclude={"hash"})])


async def replay(db, access, data):
    authorize(access, data.kind)
    e = await db.scalar(select(FxEvent).where(
        FxEvent.company_id == access.company.id, FxEvent.request_key == data.request_key))
    if e is None:
        return None
    if e.request_hash != request_identity(access, data) or e.payload["hash"] != data.hash:
        raise ManagementError("Інша операція з таким ключем уже збережена.")
    if e.kind == "reverse":
        authorize(access, e.payload["original_kind"])
    return dict(id=e.id, journal_id=e.journal_id)


def compute(book, data, rate):
    calc = Calculation(book.accounts, rate.rate)
    items = book.positions
    amount = data.amount
    if data.kind == "opening":
        row = book.openings.get(data.opening_line_id)
        value = calc.value(amount)
        if (not row or row["day"] != data.day.isoformat() or row["uah"] != money(value)
                or row["code"] not in (None, data.code)
                or (row["kind"] == "bank" and data.counterparty_id is not None)
                or (row["kind"] != "bank" and data.counterparty_id not in book.parties)):
            raise ManagementError("Звірте дату, валюту, контрагента й еквівалент із початковою проводкою.")
        item = Position(row["kind"], row["bank_id"] or 0, data.code, row["account_id"],
                        book.banks[row["bank_id"]].name if row["bank_id"] else data.reference,
                        counterparty=book.parties.get(data.counterparty_id, ""))
        calc.move(item, amount, value)
        return dict(calc.result(amount, value), bank_id=row["bank_id"], uah_bank_id=None, debt_id=None,
                    opening_journal_id=row["journal_id"], opening_line_id=row["line_id"], actual_uah=None,
                    source=snapshot(rate))
    if data.kind == "revalue":
        opened = [p for p in items.values() if p.code == data.code and p.amount]
        value = calc.revalue(opened)
        amount = sum((p.sign * p.amount for p in opened), ZERO)
    else:
        value = calc.value(amount)
        if data.kind in ("receivable", "payable"):
            if data.counterparty_id not in book.parties:
                raise ManagementError("Перевірте контрагента й підприємство.")
            calc.recognize(data, book.parties[data.counterparty_id], value)
        else:
            book.bank(data.bank_id, data.code)
            bank = items["bank", data.bank_id]
            if data.kind == "settle":
                debt = items.get(("receivable", data.debt_id)) or items.get(("payable", data.debt_id))
                if not debt or debt.code != data.code:
                    raise ManagementError("Звірте валюту й документ заборгованості.")
                calc.settle(debt, bank, amount, value)
            else:
                local = book.bank(data.uah_bank_id, "UAH")
                calc.exchange(bank, book.accounts[local.accounting_account_id], amount, value, data.actual_uah,
                              buy=data.kind == "buy")
    return dict(calc.result(amount, value), bank_id=data.bank_id, uah_bank_id=data.uah_bank_id,
                debt_id=data.debt_id, actual_uah=money(data.actual_uah) if data.actual_uah else None,
                source=snapshot(rate))


async def prepare(db, access, data):
    authorize(access, data.kind)
    if not FIRST_DAY <= data.day <= today():
        raise ManagementError("Для проведення оберіть дату від 05.11.2024 до сьогодні.")
    book = await register(db, access, data.day)
    if (book.latest or 0) != len(book.events):
        raise ManagementError("Є пізніші операції. Звірте послідовність валютного журналу.")
    if book.gaps and data.kind != "opening" and not (
            data.kind == "reverse" and book.last and book.last.kind == "opening"):
        raise ManagementError("Узгодьте валютний залишок з бухгалтерськими проводками.")
    if data.kind == "reverse":
        last = book.last
        if not last or last.id != data.event_id or last.code != data.code:
            raise ManagementError("Спочатку сторнуйте пізніші валютні операції.")
        authorize(access, last.kind)
        if last.kind == "sell":
            await check_outflow(db, access, data.day, last.payload["uah_bank_id"], D(last.payload["actual_uah"]))
        details = reverse_result(last.payload)
        details.update(original_kind=last.kind, original_journal=last.journal_id)
    elif data.kind == "match":
        orig = next((e for e in book.active if e.id == data.event_id and e.code == data.code
                     and e.kind in ("buy", "sell")), None)
        if not orig or orig.statement_line_id or orig.id in book.claims:
            raise ManagementError("Перевірте наявність незвіреної операції обміну.")
        old = orig.payload
        if data.statement_line_id not in book.options(orig.day, old["uah_bank_id"], D(old["actual_uah"]),
                                                       orig.kind, orig.id):
            raise ManagementError("Виберіть єдиний відповідний рядок виписки.")
        details = {k: old[k] for k in ("amount", "uah", "bank_id", "uah_bank_id", "debt_id", "actual_uah", "source")}
        details.update(realized="0.00", unrealized="0.00", spread="0.00", cash_effect="0.00",
                       original_kind=orig.kind, lines=[], moves=[], breakdown=[])
    else:
        if data.kind != "opening" and any(e.kind == data.kind and e.code == data.code and e.day == data.day and
               (e.payload["reference"].casefold() == data.reference.casefold() or data.kind == "revalue")
               and e.payload.get("counterparty_id") == data.counterparty_id for e in book.active):
            raise ManagementError("За цією датою вже є операція. Перевірте підставу або сторно.")
        if data.kind != "revalue" and any(e.kind == "revalue" and e.code == data.code and e.day == data.day
                                           for e in book.active):
            raise ManagementError("За цей день уже є переоцінка. Сторнуйте її перед зміною операцій.")
        rate = await rate_for(db, access.company.id, data.code, data.day)
        if data.statement_line_id is not None and data.statement_line_id not in book.options(
                data.day, data.uah_bank_id, data.actual_uah, data.kind):
            raise ManagementError("Виберіть єдиний відповідний рядок виписки для цього обміну.")
        if data.kind == "buy":
            await check_outflow(db, access, data.day, data.uah_bank_id, data.actual_uah, data.statement_line_id)
        with localcontext() as ctx:
            ctx.prec = 64
            details = compute(book, data, rate)
    details.update(statement_line_id=data.statement_line_id, reference=data.reference, counterparty_id=data.counterparty_id, account_id=data.account_id,
                   sequence_no=len(book.events) + 1, code=data.code, kind=data.kind, day=data.day.isoformat())
    details["hash"] = fingerprint([request_identity(access, data), details])
    return details


def preview(details):
    return dict({k: v for k, v in details.items() if k not in ("moves", "source")},
                rate=details["source"]["rate"], urls=[details["source"]["url"]],
                source_sha256=details["source"]["sha256"], rate_day=details["source"]["day"])


async def post(db, access, data):
    previous = await replay(db, access, data)
    if previous:
        return previous
    payload = await prepare(db, access, data)
    if data.hash != payload["hash"]:
        raise ManagementError("Змінилися дані чи курс. Заново перевірте розрахунок і проводки.")
    cid, actor = access.company.id, access.actor_id
    await ensure_period_open(cid, data.day, db)
    journal = None
    if data.kind == "reverse":
        if payload["original_journal"]:
            journal = await reverse_journal_entry(db, cid, payload["original_journal"], data.day, actor)
    elif payload["lines"]:
        journal = JournalEntry(company_id=cid, entry_date=data.day, created_by=actor,
                               status=JournalEntryStatus.DRAFT, description="FX " + data.request_key)
        journal.lines = [JournalEntryLine(line_no=i, account_id=line["account_id"],
                                          debit=D(line["debit"]), credit=D(line["credit"]),
                                          description=data.reference)
                         for i, line in enumerate(payload["lines"], 1)]
        db.add(journal)
        await db.flush()
        journal = await post_journal_entry(db, cid, journal.id)
    event = FxEvent(company_id=cid, actor_id=actor, sequence_no=payload["sequence_no"], day=data.day,
                    kind=data.kind, code=data.code, journal_id=journal.id if journal else None,
                    opening_line_id=data.opening_line_id,
                    matched_event_id=data.event_id if data.kind == "match" else None,
                    statement_line_id=data.statement_line_id, request_key=data.request_key,
                    reversal_of=data.event_id if data.kind == "reverse" else None,
                    request_hash=request_identity(access, data), payload=payload)
    db.add(event)
    await db.flush()
    return dict(id=event.id, journal_id=event.journal_id)

"""Rebuild one company's foreign subledger through a cutoff and compare to the posted UAH ledger."""
from collections import Counter, defaultdict
from datetime import date
from decimal import Decimal as D

from sqlalchemy import func, select

from app.models.account import Account
from app.models.bank_account import BankAccount
from app.models.counterparty import Counterparty
from app.models.fx import FxEvent
from app.models.opening_balance import OpeningBalance
from app.models.journal_entry import JournalEntry as Journal
from app.models.journal_entry_line import JournalEntryLine as Line
from app.services import fx_rates
from app.services.fx_calculation import CURRENCIES_FX, ZERO, Position, money, offset_kind
from app.services.management_analysis import ManagementError
from app.services.treasury import READ, today
from app.services.treasury_sources import read_position


CREATE = ("journal_entries.create", "journal_entries.approve")
MANAGE = "payments.manage"
REVERSE = "journal_entries.reverse"
CASH = ("buy", "sell", "settle", "match")


def snapshot(rate):
    return dict(code=rate.code, day=rate.day.isoformat(), nominal=str(rate.nominal), rate=str(rate.rate),
                units=rate.units, url=rate.url, sha256=rate.sha256, raw=rate.raw)


def source_check(event):
    source = event.payload["source"]
    rate = fx_rates.parse_rate(event.code, date.fromisoformat(source["day"]), source["raw"])
    if snapshot(rate) != source or (event.kind not in ("reverse", "match") and rate.day != event.day):
        raise ManagementError("Не вдалося перевірити збережене джерело курсу.")


def apply_move(positions, event, move):
    ident = move["id"] or event.id
    item = positions.setdefault((move["kind"], ident), Position(
        move["kind"], ident, move["code"], move["account_id"], move["label"],
        counterparty=move["counterparty"]))
    if item.code != event.code or item.account_id != move["account_id"]:
        raise ManagementError("Змінилась валюта або прив’язка рахунку. Звірте первинний документ.")
    item.amount += D(move["amount"])
    item.uah += D(move["uah"])
    if min(item.amount, item.uah) < 0 or (not item.amount and item.uah):
        raise ManagementError("Порушено послідовність валютних залишків.")


def totals(code, items, events, day):
    amounts = dict.fromkeys(("bank", "bank_uah", "receivable", "receivable_uah", "payable", "payable_uah",
                             "realized", "unrealized", "spread", "gain", "loss", "spread_gain", "spread_loss",
                             "cash_effect"), ZERO)
    for p in items:
        if p.code == code:
            amounts[p.kind] += p.amount
            amounts[p.kind + "_uah"] += p.uah
    groups = {"714": "gain", "945": "loss", "711": "spread_gain", "942": "spread_loss"}
    for e in events:
        if e.code != code or e.day.year != day.year:
            continue
        for field in ("realized", "unrealized", "spread", "cash_effect"):
            amounts[field] += D(e.payload[field])
        for leg in e.payload["lines"]:
            number = leg["account"]
            if number in groups:
                amounts[groups[number]] += (D(leg["credit"]) - D(leg["debit"])) * (1 if number[0] == "7" else -1)
    if (amounts["realized"] + amounts["unrealized"] != amounts["gain"] - amounts["loss"]
            or amounts["spread"] != amounts["spread_gain"] - amounts["spread_loss"]):
        raise ManagementError("Курсові різниці не збігаються з проводками.")
    return dict(code=code, **{k: money(v) for k, v in amounts.items()})


def public_event(e, reversed_ids, reverse):
    row = e.payload
    return dict(id=e.id, day=e.day.isoformat(), kind=e.kind, code=e.code, journal_id=e.journal_id,
                reversed=e.id in reversed_ids, can_reverse=reverse, reversal_of=e.reversal_of,
                rate=row["source"]["rate"], urls=[row["source"]["url"]], source_sha256=row["source"]["sha256"],
                rate_day=row["source"]["day"], actor_id=e.actor_id,
                **{k: row[k] for k in ("amount", "uah", "reference", "realized", "unrealized", "spread",
                                       "lines", "breakdown", "bank_id", "uah_bank_id", "debt_id", "actual_uah")})


class Register:
    def __init__(self, access, day):
        self.access, self.day = access, day
        self.positions, self.banks, self.warnings = {}, {}, []
        self.can_post = access.rights.issuperset(CREATE)
        self.can_reverse = self.can_post and REVERSE in access.rights

    async def load(self, db):
        cid = self.access.company.id
        chart = list(await db.scalars(select(Account).where(
            Account.company_id == cid).order_by(Account.code)))
        self.accounts = {a.id: a for a in chart if a.is_postable and a.is_active}
        monetary = {a.id for a in chart if a.code.startswith(("312", "362", "632"))}
        self.parties = {i: n for i, n in await db.execute(select(Counterparty.id, Counterparty.name).where(
            Counterparty.company_id == cid, Counterparty.is_active.is_(True)).order_by(Counterparty.name, Counterparty.id))}
        catalog = list(await db.scalars(select(BankAccount).where(
            BankAccount.company_id == cid).order_by(BankAccount.id)))
        usage = Counter(b.accounting_account_id for b in catalog)
        for bank in catalog:
            code, gl = bank.currency_code, self.accounts.get(bank.accounting_account_id)
            if not bank.is_active or code not in (*CURRENCIES_FX, "UAH"):
                continue
            if (not gl or gl.account_type != "asset" or usage[gl.id] != 1
                    or not gl.code.startswith("311" if code == "UAH" else "312")):
                self.warnings.append(f"Перевірте окремий рахунок обліку для {bank.name} ({code}).")
                continue
            self.banks[bank.id] = bank
            if code != "UAH":
                self.positions["bank", bank.id] = Position("bank", bank.id, code, gl.id, bank.name)

        self.events = list(await db.scalars(select(FxEvent).where(
            FxEvent.company_id == cid, FxEvent.day <= self.day).order_by(FxEvent.sequence_no)))
        self.reversed = {e.reversal_of for e in self.events if e.reversal_of}
        self.active = []
        for e in self.events:
            source_check(e)
            if e.kind == "reverse" or e.id in self.reversed:
                continue
            self.active.append(e)
            for move in e.payload["moves"]:
                if move["kind"] == "bank" and move["id"] not in self.banks:
                    raise ManagementError("Перевірте рахунок, пов’язаний з валютними операціями.")
                apply_move(self.positions, e, move)
        self.last = self.active[-1] if self.active else None
        self.latest = await db.scalar(select(func.max(FxEvent.sequence_no)).where(FxEvent.company_id == cid))
        linked = {p.account_id for p in self.positions.values()}
        linked.update(b.accounting_account_id for b in self.banks.values())
        linked.update(monetary)
        balances = await db.execute(select(Line.account_id, func.sum(Line.debit - Line.credit)).join(
            Journal, Journal.id == Line.journal_entry_id).where(
            Journal.company_id == cid, Journal.entry_date <= self.day, Journal.status.in_(("posted", "reversed")),
            Line.account_id.in_(linked)).group_by(Line.account_id))
        self.ledger = dict(balances.all())
        expected = defaultdict(lambda: ZERO)
        for p in self.positions.values():
            expected[p.account_id] += p.sign * p.uah
        monitored = set(expected) | monetary
        self.gaps = [i for i in sorted(monitored)
                     if (i not in self.accounts and expected[i]) or expected[i] != self.ledger.get(i, ZERO)]
        if self.gaps:
            numbers = ", ".join(self.accounts[i].code if i in self.accounts else str(i) for i in self.gaps)
            self.warnings.append(f"Облік і валютний реєстр не збігаються за рахунками {numbers}. Перевірте залишки.")
        assigned = {e.opening_line_id for e in self.active if e.kind == "opening"}
        self.openings = {}
        by_account = {b.accounting_account_id: b for b in self.banks.values() if b.currency_code != "UAH"}
        for row in await db.execute(select(
                Line.id, Line.account_id, Line.debit, Line.credit, Line.description, Journal.id.label("journal_id"),
                Journal.entry_date).join(Journal, Journal.id == Line.journal_entry_id).join(OpeningBalance,
                (OpeningBalance.id == Journal.opening_balance_id) & (OpeningBalance.company_id == cid)
                & (OpeningBalance.journal_entry_id == Journal.id)
                & (OpeningBalance.opening_date == Journal.entry_date)).where(
                Journal.company_id == cid, Journal.entry_date <= self.day, Journal.status == "posted",
                Journal.reversal_of_id.is_(None), Line.account_id.in_(monetary)).order_by(Journal.entry_date, Line.id)):
            if row.id in assigned or row.account_id not in self.accounts:
                continue
            account = self.accounts[row.account_id].code
            bank = by_account.get(row.account_id)
            if not (bank and row.debit or account == "362" and row.debit or account == "632" and row.credit):
                continue
            self.openings[row.id] = dict(line_id=row.id, journal_id=row.journal_id, day=row.entry_date.isoformat(),
                account=account, account_id=row.account_id, description=row.description or "",
                kind="bank" if bank else "receivable" if account == "362" else "payable",
                uah=money(row.credit or row.debit), bank_id=bank.id if bank else None,
                code=bank.currency_code if bank else None)
        if self.openings:
            self.warnings.append("Звірте первинні документи й додайте валютні суми до початкових проводок.")
        self.claims = {e.matched_event_id: e.statement_line_id for e in self.active if e.matched_event_id}
        self.statements = []
        if self.can_post and MANAGE in self.access.rights:
            position = await read_position(db, cid, self.day)
            self.statements = [dict(id=x["id"], bank_id=x["bank_account_id"], day=x["date"],
                                    amount=x["amount"])
                               for x in position["reconciliation"]["lines"]
                               if x["status"] == "unmatched" and not x["candidate_ids"]]
        return self

    def options(self, day, bank, amount, kind, event_id=None):
        value = money(amount if kind == "sell" else -amount)
        rows = [x["id"] for x in self.statements
                if x["day"] == day.isoformat() and x["amount"] == value and x["bank_id"] == bank]
        if len(rows) != 1:
            return []
        for e in self.active:
            if (e.kind == kind and e.day == day and e.id != event_id and not e.statement_line_id
                    and e.id not in self.claims and e.payload["uah_bank_id"] == bank
                    and D(e.payload["actual_uah"]) == amount):
                return []
        return rows

    def bank(self, ident, currency):
        bank = self.banks.get(ident)
        if not bank or bank.currency_code != currency:
            raise ManagementError("Перевірте валюту й прив’язку банківського рахунку.")
        return bank

    def report(self):
        access = self.access
        latest = self.latest == len(self.events)
        can_reverse = latest and self.can_reverse and (not self.gaps or bool(self.last and self.last.kind == "opening"))
        rows = [public_event(e, self.reversed, can_reverse and e is self.last and (
                e.kind not in CASH or MANAGE in access.rights)) for e in reversed(self.events)]
        by_id = {e.id: e for e in self.active}
        for row in rows:
            e = by_id.get(row["id"])
            row["opening_line_id"] = e.opening_line_id if e else None
            row["opening_journal_id"] = e.payload.get("opening_journal_id") if e else None
            row["statement_line_id"] = self.claims.get(row["id"], e.statement_line_id if e else None)
            row["match_ids"] = (self.options(e.day, row["uah_bank_id"], D(row["actual_uah"]), e.kind, e.id)
                                if e and e.kind in ("buy", "sell") and not row["statement_line_id"] else [])
        banks = []
        for b in self.banks.values():
            item = self.positions.get(("bank", b.id))
            banks.append(dict(id=b.id, name=b.name, code=b.currency_code,
                              account=self.accounts[b.accounting_account_id].code,
                              amount=money(item.amount) if item else None,
                              uah=money(self.ledger.get(b.accounting_account_id, ZERO))))
        debts = [dict(id=p.id, kind=p.kind, code=p.code, reference=p.label, counterparty=p.counterparty,
                      amount=money(p.amount), uah=money(p.uah))
                 for p in self.positions.values() if p.kind != "bank" and p.amount]
        accounts = [dict(id=a.id, name=a.name, code=a.code, kind=offset_kind(a))
                    for a in self.accounts.values() if offset_kind(a)]
        if self.gaps:
            # Do not publish a misleading net total when only part of the UAH ledger was explained.
            for row in banks:
                if self.banks[row["id"]].accounting_account_id in self.gaps:
                    row["amount"] = None
        return dict(company_id=access.company.id, company_name=access.company.name,
                    day=self.day.isoformat(), today=today().isoformat(),
                    can_open=self.can_post and bool(self.openings),
                    openings=list(self.openings.values()) if self.can_post else [],
                    can_post=self.can_post and not self.gaps, can_reverse=can_reverse,
                    can_manage=MANAGE in access.rights, banks=banks, accounts=accounts,
                    counterparties=[dict(id=i, name=n) for i, n in self.parties.items()] if self.can_post else [],
                    debts=debts, events=rows, statement_lines=self.statements, warnings=self.warnings,
                    totals=[] if self.gaps else [totals(code, self.positions.values(), self.events, self.day)
                                                 for code in CURRENCIES_FX])


async def register(db, access, day):
    access.check(*READ)
    if day > today():
        raise ManagementError("Оберіть звітну дату не пізніше сьогодні.")
    return await Register(access, day).load(db)

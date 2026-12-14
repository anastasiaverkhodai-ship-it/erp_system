"""Dated commercial AR/AP statements and open balances, in source currency."""
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import date, datetime, time, timezone

from sqlalchemy import select
from sqlalchemy.orm import aliased

from app.models.counterparty import Counterparty
from app.models.counterparty_open_item import CounterpartyOpenItem as Item
from app.models.fx import FxEvent
from app.models.invoice_fulfillment_allocation import InvoiceFulfillmentAllocation as Fulfillment
from app.models.journal_entry import JournalEntry as Journal
from app.models.opening_balance import OpeningBalance as Opening
from app.models.payment import Payment
from app.models.payment_settlement_allocation import PaymentSettlementAllocation as Settlement
from app.models.purchase_return_recognition_event import PurchaseReturnRecognitionEvent as PurchaseReturn
from app.models.sales_recognition_event import SalesRecognitionEvent as Sale
from app.models.sales_return_recognition_event import SalesReturnRecognitionEvent as SalesReturn
from app.models.trade_document import TradeDocument as Invoice
from app.models.trade_return_event import TradeReturnEvent as Return
from app.models.trade_value_correction_event import TradeValueCorrectionEvent as Correction
from app.services.fx_register import source_check
from app.services.management_analysis import ManagementError, _cents, _money
from app.services.reports_common import metric, report, row
from app.services.sales_ar_aging_calculation_service import classify_sales_ar_aging


PERMISSIONS = ("counterparties.read", "counterparty_open_items.read", "trade_documents.read",
               "trade_documents.allocations.read", "payments.read", "payments.settlements.read",
               "documents.read", "bank_accounts.read", "cash_desks.read")
SIDES = {"customer": "Покупець", "supplier": "Постачальник"}
DEBTS = {"receivable": "customer", "payable": "supplier"}
TRADE = {"sale": "customer", "purchase": "supplier"}
BANDS = {"current": "Строк не минув", "1_30": "1–30", "31_60": "31–60",
         "61_90": "61–90", "91_plus": "91+"}
PARTY = [("party", "Контрагент", "text"), ("side", "Роль", "text"), ("currency", "Валюта", "text")]
STATEMENT = PARTY + [
    ("day", "Дата", "date"), ("document", "Операція", "text"), ("opening", "До операції", "money"),
    ("increase", "Збільшення", "money"), ("decrease", "Зменшення", "money"), ("closing", "Після операції", "money")]
AGING = PARTY + [
    ("document", "Документ", "text"), ("day", "Дата", "date"), ("due", "Строк оплати", "date"),
    ("days", "Днів прострочення", "qty"), ("band", "Група", "text"), ("balance", "Залишок", "money")]


def _day(stamp):
    return stamp.astimezone(timezone.utc).date() if stamp else None


def _check(condition):
    if not condition:
        raise ManagementError("Звірте джерело, дату, валюту та суми операцій взаєморозрахунків.")


@dataclass
class Position:
    side: str
    party: int
    currency: str
    day: date
    name: str
    source: str
    principal: int
    due: date | None = None
    contract: int | None = None
    cancelled: date | None = None
    balance: int = 0
    allocated: int = 0
    history: list = field(default_factory=list)

    @property
    def key(self):
        return self.side, self.party, self.currency

    def details(self):
        return {"Контрагент №": str(self.party), "Джерело": self.source,
                "Договір №": str(self.contract) if self.contract else None,
                "Строк оплати": self.due.isoformat() if self.due else None}


class Book:
    """One signed movement per economic event. Allocation only moves a balance between documents."""

    def __init__(self, spec, parties):
        self.spec = spec
        self.parties = parties
        self.rows = defaultdict(list)
        self.positions = []
        self.warnings = []

    def add(self, p):
        _check(p.party in self.parties and p.day <= self.spec.end and p.principal)
        self.positions.append(p)
        self.change(p, p.day, p.principal, p.name, p.source)
        if p.cancelled and p.cancelled <= self.spec.end:
            self.change(p, p.cancelled, -p.principal, f"Сторно · {p.name}", p.source)

    def change(self, p, day, amount, description, source, payment=None):
        _check(p.day <= day <= self.spec.end)
        impact = amount
        if payment:
            _check(p.key == payment.key and payment.day <= day
                   and (payment.contract is None or payment.contract == p.contract))
            p.allocated -= amount
            payment.allocated -= amount
            payment.balance -= amount
            payment.history.append(source)
            impact = 0
        p.balance += amount
        p.history.append(source)
        details = {**p.details(), "Операція": source, "Підстава": p.name}
        if payment:
            details.update({"Платіж": payment.source, "Сума розподілу": _money(-amount)})
        self.rows[p.key].append((day, description, impact, details))

    def visible(self, key):
        side, ident, _ = key
        return (self.spec.side in (None, side) and self.spec.counterparty_id in (None, ident))

    def identity(self, key):
        side, ident, code = key
        return dict(party=self.parties[ident], side=SIDES[side], currency=code)

    def statement(self):
        result = []
        for key in sorted(self.rows):
            if not self.visible(key):
                continue
            events = sorted(self.rows[key], key=lambda event: event[0])
            balance = sum(impact for day, _, impact, _ in events if day < self.spec.start)
            if balance and events[-1][0] < self.spec.start:
                events.append((self.spec.start, "Перенесено без руху", 0, {"Контрагент №": str(key[1])}))
            for day, label, impact, details in events:
                if day < self.spec.start:
                    continue
                result.append(row(dict(**self.identity(key), day=day.isoformat(), document=label,
                                       opening=_money(balance), increase=_money(max(0, impact)),
                                       decrease=_money(max(0, -impact)), closing=_money(balance + impact)),
                                  details=details))
                balance += impact
        return result

    def render(self):
        aging = self.spec.kind == "aging"
        balances, overdue, items = defaultdict(int), defaultdict(int), []
        unknown = advance = non_uah = False
        for p in sorted(self.positions, key=lambda x: (x.key, x.due or date.max, x.day, x.source)):
            _check(0 <= p.allocated <= abs(p.principal))
            # A credit can arise from an actual payment, never from an excess return.
            if p.principal > 0:
                _check(p.balance + p.allocated >= 0)
            if p.cancelled and p.cancelled <= self.spec.end:
                _check(not p.allocated and not p.balance)
            if not self.visible(p.key) or not p.balance:
                continue
            non_uah |= p.currency != "UAH"
            days = None
            if p.balance < 0:
                band = "Нерозподілено" if p.principal < 0 else "Переплата"
                advance = True
            elif not p.due:
                band = "Строк не вказано"
                unknown = True
            else:
                days, bucket = classify_sales_ar_aging(due_date=p.due, as_of_date=self.spec.end)
                band = BANDS[bucket.value]
            if p.currency == "UAH":
                balances[p.side] += max(0, p.balance)
                if days:
                    overdue[p.side] += p.balance
            if aging:
                items.append(row(dict(**self.identity(p.key), day=p.day.isoformat(), document=p.name,
                                      due=p.due.isoformat() if p.due else None, band=band,
                                      days=str(days) if days is not None else None, balance=_money(p.balance)),
                                 details={**p.details(), "Початкова сума": _money(p.principal),
                                          "Розподілено": _money(p.allocated), "Рухи": ", ".join(p.history)}))
        notes = list(self.warnings)
        if unknown:
            notes.append("Для боргів без строку оплати прострочення не визначене.")
        if advance:
            notes.append("Аванси й переплати показано зі знаком мінус. Вони не закривають інші рахунки автоматично.")
        if non_uah:
            notes.append("Валютні залишки показано окремо в оригінальній валюті. Підсумки охоплюють лише гривню.")
        metrics = [metric("Покупці винні", _money(balances["customer"]), "грн"),
                   metric("Прострочили покупці", _money(overdue["customer"]), "грн"),
                   metric("До сплати постачальникам", _money(balances["supplier"]), "грн"),
                   metric("Прострочено постачальникам", _money(overdue["supplier"]), "грн")]
        return report(AGING if aging else STATEMENT, items if aging else self.statement(), metrics, notes)


async def _items(db, cid, book):
    end = book.spec.end
    reversal = aliased(Journal)
    query = select(Item, Invoice, Opening, Journal, reversal.entry_date).select_from(Item).outerjoin(
        Invoice, (Invoice.company_id == cid) & (Invoice.id == Item.trade_document_id)).outerjoin(
        Opening, (Opening.company_id == cid) & (Opening.id == Item.opening_balance_id)).outerjoin(
        Journal, (Journal.company_id == cid) & (Journal.id == Opening.journal_entry_id)).outerjoin(
        reversal, (reversal.company_id == cid) & (reversal.reversal_of_id == Journal.id)
        & reversal.status.in_(("posted", "reversed"))).where(
            Item.company_id == cid, Item.document_date <= end).order_by(Item.id)
    positions, invoices = {}, {}
    for item, doc, opening, journal, reversed_on in await db.execute(query):
        side = DEBTS[item.item_type]
        _check(item.id not in positions)
        if doc:
            _check(doc.kind == "invoice" and doc.status != "draft" and TRADE[doc.direction] == side
                   and doc.currency_code == item.currency_code and doc.counterparty_id == item.counterparty_id
                   and doc.contract_id == item.contract_id and doc.document_date == item.document_date
                   and (doc.status != "cancelled" or doc.cancelled_at is not None))
            day, cancelled = doc.document_date, _day(doc.cancelled_at)
            name, source = f"Рахунок {doc.number}", f"Рахунок №{doc.id}, стаття №{item.id}"
        else:
            _check(opening and journal)
            if opening.opening_date > end or journal.status == "draft":
                continue
            _check(journal.entry_date == opening.opening_date and journal.opening_balance_id == opening.id
                   and (journal.status != "reversed" or reversed_on is not None))
            day, cancelled = opening.opening_date, reversed_on
            name = f"Вхідний залишок {item.opening_reference or item.id}"
            source = f"Стаття №{item.id}, початковий запис №{journal.id} від {item.document_date}"
        p = Position(side, item.counterparty_id, item.currency_code, day, name, source,
                     _cents(item.original_amount), item.due_date, item.contract_id, cancelled)
        book.add(p)
        positions[item.id] = p
        if doc:
            invoices[doc.id] = p
    # Do not silently present an incomplete register as a settled company.
    missing = select(Invoice.id).outerjoin(Item, (Item.company_id == cid)
        & (Item.trade_document_id == Invoice.id)).where(
            Invoice.company_id == cid, Invoice.kind == "invoice", Invoice.document_date <= end,
            Invoice.status.in_(("confirmed", "partially_fulfilled", "fulfilled")), Item.id.is_(None))
    if book.spec.counterparty_id is not None:
        missing = missing.where(Invoice.counterparty_id == book.spec.counterparty_id)
    if book.spec.side:
        missing = missing.where(Invoice.direction == ("sale" if book.spec.side == "customer" else "purchase"))
    if await db.scalar(missing.limit(1)):
        book.warnings.append("Деякі підтверджені рахунки відсутні в реєстрі боргів. Звірте статті розрахунків.")
    return positions, invoices


async def _payments(db, cid, book, items):
    end = book.spec.end
    payments = {}
    for pay in await db.scalars(select(Payment).where(
            Payment.company_id == cid, Payment.payment_date <= end,
            Payment.confirmed_at.is_not(None)).order_by(Payment.id)):
        side = "customer" if pay.direction == "incoming" else "supplier"
        p = Position(side, pay.counterparty_id, pay.currency_code, pay.payment_date,
                     f"Платіж {pay.number}", f"Платіж №{pay.id}", -_cents(pay.amount),
                     contract=pay.contract_id, cancelled=pay.cancellation_entry_date or _day(pay.cancelled_at))
        payments[pay.id] = p
        book.add(p)
    cutoff = datetime.combine(end, time.max, tzinfo=timezone.utc)
    for link in await db.scalars(select(Settlement).where(
            Settlement.company_id == cid, Settlement.created_at <= cutoff).order_by(Settlement.id)):
        day, reverse = _day(link.created_at), _day(link.reversed_at)
        p, pay = items.get(link.open_item_id), payments.get(link.payment_id)
        _check(p and pay and (not p.cancelled or day <= p.cancelled)
               and (not pay.cancelled or day <= pay.cancelled))
        amount, source = _cents(link.amount), f"Розподіл №{link.id}"
        label = f"{pay.name} → {p.name}"
        book.change(p, day, -amount, f"Розподіл · {label}", source, pay)
        if reverse and reverse <= end:
            _check(reverse >= day)
            book.change(p, reverse, amount, f"Сторно розподілу · {label}", f"Сторно №{link.id}", pay)


def _adjust(book, invoices, originals, event, invoice_id, direction, day, delta, label, reference):
    p = invoices.get(invoice_id)
    if p is None:
        book.warnings.append("Є зміни рахунків без статті розрахунків. Звірте первинні документи.")
        return
    _check(p.side == TRADE[direction] and p.currency == event.currency_code)
    if event.reversal_of_id:
        previous = originals.pop(event.reversal_of_id, None)
        _check(previous and previous[0] == reference and previous[1] == delta and previous[2] <= day)
        delta = -delta
        label = f"Сторно · {label}"
    else:
        originals[event.id] = (reference, delta, day)
    book.change(p, day, delta, f"{label} · {p.name}", f"{label} №{event.id}")


async def _adjustments(db, cid, book, invoices):
    end = book.spec.end
    originals = {}
    for event in await db.scalars(select(Correction).where(
            Correction.company_id == cid, Correction.correction_date <= end).order_by(Correction.id)):
        delta = _cents(event.corrected_gross_amount) - _cents(event.original_gross_amount)
        _adjust(book, invoices, originals, event, event.trade_document_id, event.direction,
                event.correction_date, delta, "Зміна вартості", event.trade_document_line_id)

    # A returned shipment can cover several invoices. Follow the actual recognized share.
    for model in (SalesReturn, PurchaseReturn):
        query = select(model, Return, Fulfillment).select_from(model).join(
            Return, (Return.company_id == cid) & (Return.id == model.trade_return_event_id))
        if model == SalesReturn:
            query = query.join(Sale, (Sale.company_id == cid) & (Sale.id == model.sales_recognition_event_id))
            link = Sale.invoice_fulfillment_allocation_id
        else:
            link = PurchaseReturn.invoice_fulfillment_allocation_id
        query = query.join(Fulfillment, (Fulfillment.company_id == cid) & (Fulfillment.id == link)).where(
            model.company_id == cid, model.recognition_date <= end).order_by(model.id)
        originals = {}
        for event, returned, allocation in await db.execute(query):
            _check(returned.original_fulfillment_line_id == allocation.fulfillment_line_id
                   and returned.direction == ("sale" if model == SalesReturn else "purchase")
                   and returned.return_date <= event.recognition_date)
            _adjust(book, invoices, originals, event, allocation.invoice_id, returned.direction,
                    event.recognition_date, -_cents(event.returned_gross_amount),
                    f"Повернення за документом №{returned.return_document_id}",
                    (returned.id, allocation.id))


def _foreign(book, events):
    active, debts = {}, {}
    for event in events:
        source_check(event)
        undo = event.kind == "reverse"
        if undo:
            original = active.pop(event.reversal_of, None)
            _check(original and original.code == event.code and original.day <= event.day)
        else:
            active[event.id] = original = event
        for move in original.payload["moves"]:
            if move["kind"] == "bank":
                continue
            side = DEBTS[move["kind"]]
            _check(move["code"] == event.code)
            amount = _cents(move["amount"])
            ident = move["id"] or original.id
            source = f"Валютна операція №{event.id}"
            if not move["id"] and not undo:
                _check(amount > 0 and ident not in debts and original.kind in (move["kind"], "opening"))
                p = Position(side, original.payload["counterparty_id"], event.code, event.day,
                             original.payload["reference"], source, amount)
                book.add(p)
                debts[ident] = p, move["account_id"]
                continue
            p, account = debts[ident]
            _check(p.currency == event.code and p.side == side and account == move["account_id"])
            if not amount:  # UAH remeasurement does not change contractual currency units.
                continue
            label = "Сторно" if undo else "Погашення"
            book.change(p, event.day, -amount if undo else amount, f"{label} · {p.name}", source)
            _check(0 <= p.balance <= p.principal)


async def debt_report(db, company_id: int, spec) -> dict:
    parties = dict((await db.execute(select(Counterparty.id, Counterparty.name).where(
        Counterparty.company_id == company_id))).all())
    book = Book(spec, parties)
    try:
        items, invoices = await _items(db, company_id, book)
        await _adjustments(db, company_id, book, invoices)
        await _payments(db, company_id, book, items)
        events = await db.scalars(select(FxEvent).where(
            FxEvent.company_id == company_id, FxEvent.day <= spec.end).order_by(FxEvent.sequence_no))
        _foreign(book, events)
        return book.render()
    except ManagementError:
        raise
    except (LookupError, ValueError, TypeError, ArithmeticError) as exc:
        raise ManagementError("Неможливо відновити історію розрахунків. Звірте первинні документи.") from exc

"""Operational monetary items. Exact cost relief on partial and final settlements."""
from dataclasses import dataclass
from decimal import Decimal as D, localcontext

from app.services.currency_catalog_service import SYSTEM_CURRENCY_CATALOG as CURRENCIES
from app.services.currency_conversion_service import convert_currency_amount
from app.services.exchange_rate_catalog import ExchangeRateCatalog
from app.services.exchange_rate_definition import ExchangeRateDefinition
from app.services.management_analysis import ManagementError
from app.services.money_rounding import round_currency_amount


ZERO = D("0.00")
LIMIT = D("10000000000000000")
CURRENCIES_FX = tuple(c.code for c in CURRENCIES.all() if c.code in ("USD", "EUR"))


def money(value):
    if not value.is_finite() or value != value.quantize(D(".01")):
        raise ManagementError("Перевірте точність суми.")
    return format(value or ZERO, ".2f")


def quote(amount, source, target, day, rates):
    """No intermediate rounding when crossing two official UAH quotations."""
    if source == target:
        return money(amount)
    with localcontext() as ctx:
        ctx.prec = 64
        catalog = ExchangeRateCatalog(tuple(
            ExchangeRateDefinition(CURRENCIES.get(code), CURRENCIES.get("UAH"), day, rate)
            for code, rate in rates.items() if code != "UAH"))
        uah = convert_currency_amount(amount, source, "UAH", day, catalog, use_effective_rate=False)
        # Divide by the direct rate to avoid rounding an inverse before multiplication.
        converted = uah / catalog.get_rate(target, "UAH", day)
        return money(round_currency_amount(converted, target))


@dataclass
class Position:
    kind: str
    id: int
    code: str
    account_id: int
    label: str
    amount: D = ZERO
    uah: D = ZERO
    counterparty: str = ""

    @property
    def sign(self):
        return -1 if self.kind == "payable" else 1

    def basis(self, amount):
        if not ZERO < amount <= self.amount:
            raise ManagementError("Сума перевищує залишок у вибраній валюті.")
        if amount == self.amount:
            return self.uah
        with localcontext() as ctx:
            ctx.prec = 64
            return round_currency_amount(self.uah * amount / self.amount, "UAH")


def offset_kind(account):
    code = account.code
    if account.account_type == "income" and code.startswith(("701", "702", "703", "712", "713", "719")):
        return "receivable"
    if account.account_type == "expense" and code.startswith(("91", "92", "93", "949")):
        return "payable"
    if account.account_type == "asset" and code.startswith(("20", "22", "28")):
        return "payable"
    return None


class Calculation:
    def __init__(self, accounts, rate):
        self.accounts = accounts
        self.rate = rate
        self.lines = []
        self.moves = []
        self.breakdown = []
        self.realized = self.unrealized = self.spread = self.cash_effect = ZERO

    def value(self, amount):
        result = round_currency_amount(amount * self.rate, "UAH")
        if not ZERO < result < LIMIT:
            raise ManagementError("Гривнева сума поза межами точності проводки.")
        return result

    def pair(self, dr, cr, value):
        if value == ZERO:
            return
        if not ZERO < value < LIMIT or dr.id == cr.id:
            raise ManagementError("Перевірте рахунки та суму проводки.")
        for account, debit, credit in ((dr, value, ZERO), (cr, ZERO, value)):
            self.lines.append(dict(account=account.code, account_id=account.id,
                                   debit=money(debit), credit=money(credit)))

    def move(self, p, amount, uah):
        if min(p.amount + amount, p.uah + uah) < 0:
            raise ManagementError("Недостатня сума на рахунку або за документом.")
        self.moves.append(dict(kind=p.kind, id=p.id, code=p.code, account_id=p.account_id,
                               label=p.label, counterparty=p.counterparty, amount=money(amount), uah=money(uah)))

    def adjust(self, p, delta, *, realized):
        # Delta is the change in the item's carrying amount. A larger liability is a loss.
        effect = p.sign * delta
        account = self.accounts[p.account_id]
        if effect > 0:
            self.pair(account, self.special("714"), effect)
        if effect < 0:
            self.pair(self.special("945"), account, -effect)
        if p.kind == "bank":
            self.cash_effect += effect
        if realized:
            self.realized += effect
        else:
            self.unrealized += effect

    def special(self, code):
        account = next((a for a in self.accounts.values() if a.code == code), None)
        role = {"714": "income", "711": "income", "945": "expense", "942": "expense",
                "362": "asset", "632": "liability"}[code]
        if not account or account.account_type != role:
            raise ManagementError(f"Перевірте призначення та активність рахунку {code}.")
        return account

    def recognize(self, data, name, value):
        offset = self.accounts.get(data.account_id)
        if not offset or offset_kind(offset) != data.kind:
            raise ManagementError("Виберіть допустимий кореспондуючий рахунок для документа.")
        ar = data.kind == "receivable"
        account = self.special("362" if ar else "632")
        item = Position(data.kind, 0, data.code, account.id, data.reference, counterparty=name)
        self.pair(account if ar else offset, offset if ar else account, value)
        self.move(item, data.amount, value)

    def settle(self, debt, bank, amount, value):
        basis = debt.basis(amount)
        self.adjust(debt, value - basis, realized=True)
        self.move(debt, -amount, -basis)
        ar_gl, bank_gl = self.accounts[debt.account_id], self.accounts[bank.account_id]
        if debt.kind == "receivable":
            self.pair(bank_gl, ar_gl, value)
            self.move(bank, amount, value)
        else:
            spent = bank.basis(amount)
            self.adjust(bank, value - spent, realized=True)
            self.pair(ar_gl, bank_gl, value)
            self.move(bank, -amount, -spent)

    def exchange(self, bank, local, amount, value, actual, *, buy):
        fx_gl = self.accounts[bank.account_id]
        if buy:
            self.move(bank, amount, value)
            self.spread = value - actual
        else:
            spent = bank.basis(amount)
            self.adjust(bank, value - spent, realized=True)
            self.move(bank, -amount, -spent)
            self.spread = actual - value
        dr, cr = (fx_gl, local) if buy else (local, fx_gl)
        self.pair(dr, cr, min(value, actual))
        if self.spread > 0:
            self.pair(dr, self.special("711"), self.spread)
        if self.spread < 0:
            self.pair(self.special("942"), cr, -self.spread)

    def revalue(self, positions):
        total = ZERO
        for p in positions:
            if not p.amount:
                continue
            after = self.value(p.amount)
            delta = after - p.uah
            self.adjust(p, delta, realized=False)
            self.move(p, ZERO, delta)
            total += p.sign * after
            self.breakdown.append(dict(label=p.label, amount=money(p.amount), before=money(p.uah),
                                       after=money(after), delta=money(p.sign * delta)))
        if not self.breakdown:
            raise ManagementError("Немає відкритих монетарних статей у цій валюті.")
        return total

    def result(self, amount, value):
        if sum(D(row["debit"]) - D(row["credit"]) for row in self.lines):
            raise ManagementError("Порушено баланс гривневої проводки.")
        return dict(amount=money(amount), uah=money(value), lines=self.lines, moves=self.moves,
                    breakdown=self.breakdown, realized=money(self.realized), unrealized=money(self.unrealized),
                    spread=money(self.spread), cash_effect=money(self.cash_effect))


def reverse_result(original):
    out = {k: original[k] for k in ("amount", "uah", "bank_id", "uah_bank_id", "debt_id", "actual_uah", "source")}
    for key in ("realized", "unrealized", "spread", "cash_effect"):
        out[key] = money(-D(original[key]))
    out.update(lines=[dict(x, debit=x["credit"], credit=x["debit"]) for x in original["lines"]],
               moves=[], breakdown=[dict(x, before=x["after"], after=x["before"], delta=money(-D(x["delta"])))
                                    for x in original["breakdown"]])
    return out

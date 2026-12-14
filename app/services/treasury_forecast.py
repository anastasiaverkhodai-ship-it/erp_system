"""Daily treasury planning. All arithmetic is in integer kopiykas."""
from collections import defaultdict
from datetime import date, timedelta

from app.services.budget_analysis import _cents, _uah
from app.services.management_analysis import ManagementError


def _key(p):
    return p["kind"], p["resource_id"]


def _held_banks(audit):
    # A missing debit may make a known book balance look spendable twice.
    return {line["bank_account_id"] for line in audit["lines"]
            if line["status"] == "conflict" or _cents(line["unmatched_amount"]) < 0}


def project(position, payments, horizon):
    start = date.fromisoformat(position["as_of"])
    threshold = _cents(horizon.minimum)
    held = _held_banks(position["reconciliation"])
    warnings = list(position["warnings"])
    reserves, flows = defaultdict(int), defaultdict(list)
    for p in payments:
        due = date.fromisoformat(p["date"])
        amount = _cents(p["amount"])
        if amount <= 0:
            raise ManagementError("Перевірте суму платежу.")
        if p["direction"] == "outgoing" and p["state"] in ("approved", "scheduled"):
            reserves[_key(p)] += amount
        if p["direction"] == "outgoing" and p["state"] in ("pending", "approved", "scheduled"):
            flows[max(due, start)].append((p, -amount))
            if due < start:
                warnings.append(f"Прострочену заявку №{p['number']} включено на сьогодні.")
        elif p["direction"] == "incoming" and p["state"] in ("draft", "scheduled"):
            if due < start:
                warnings.append(f"Прострочене надходження №{p['number']} виключено з прогнозу.")
            else:
                flows[due].append((p, amount))

    resources, accounts = [], {}
    for item in position["resources"]:
        key = item["kind"], item["id"]
        if key in accounts:
            raise ManagementError("Повтор джерела коштів.")
        notes = list(item["warnings"])
        if key[0] == "bank" and key[1] in held:
            notes.append("Є незвірене списання або суперечність у виписці. Перевірте рахунок.")
        balance = None if item["balance"] is None else _cents(item["balance"])
        blocked = item["blocked"] or bool(notes) or balance is None
        free = None if blocked else balance - reserves[key]
        if free is not None and free < 0:
            notes.append("Залишок не покриває погоджені заявки.")
            blocked = True
        accounts[key] = None if blocked else balance
        resources.append(dict(item, blocked=blocked, warnings=notes, reserved=_uah(reserves[key]),
                              available=_uah(free)))
    known = set(accounts)
    if any(key not in known and value for key, value in reserves.items()) or any(
            _key(p) not in known for entries in flows.values() for p, _ in entries):
        warnings.append("Є планові платежі без доступного джерела. Звірте рахунки та каси.")
        complete = False
    else:
        complete = bool(accounts) and all(v is not None for v in accounts.values())
    if not complete:
        warnings.append("Для повного прогнозу перевірте всі джерела. Відсутні суми не замінено нулями.")
    available = sum(accounts.values()) - sum(reserves.values()) if complete else None
    known_book = bool(resources) and all(item["balance"] is not None for item in resources)
    book = sum(_cents(item["balance"]) for item in resources) if known_book else None
    first_gap, worst, closing = None, 0, None
    calendar = []
    # Start with ledger balances. Approved payments reduce them exactly once,
    # on the relevant calendar day. The reserve only reduces funds available now.
    for offset in range(horizon.days):
        day = start + timedelta(days=offset)
        incoming = pending = approved = 0
        for p, amount in flows[day]:
            if amount > 0:
                incoming += amount
            elif p["direction"] == "outgoing" and p["state"] in ("approved", "scheduled"):
                approved -= amount
            else:
                pending -= amount
            key = _key(p)
            if accounts.get(key) is not None:
                accounts[key] += amount
        risks = [f"{item['name']} — нестача {_uah(-value)} грн" for item in resources
                 if (value := accounts[item["kind"], item["id"]]) is not None and value < 0]
        closing = sum(accounts.values()) if complete else None
        gap = max(0, threshold - closing) if complete else None
        if gap:
            first_gap = first_gap or day.isoformat()
            worst = max(worst, gap)
        calendar.append(dict(date=day.isoformat(), incoming=_uah(incoming), pending=_uah(pending),
                             approved=_uah(approved), outgoing=_uah(approved + pending), risks=risks,
                             closing=_uah(closing), gap=_uah(gap)))
    if any(row["risks"] for row in calendar):
        warnings.append("Є нестача на окремому джерелі. Перегляньте дні ризику в календарі.")
    total = dict(balance=_uah(book), reserved=_uah(sum(reserves.values())), available=_uah(available),
                 closing=_uah(closing), minimum=_uah(threshold), first_gap=first_gap,
                 shortfall=_uah(worst) if complete else None)
    return dict(position, resources=resources, payments=payments, calendar=calendar, total=total,
                warnings=list(dict.fromkeys(warnings)))


def require_funds(forecast, kind, source_id, amount, *, already_reserved):
    item = next((x for x in forecast["resources"] if (x["kind"], x["id"]) == (kind, source_id)), None)
    if not item or item["blocked"] or item["available"] is None:
        raise ManagementError("Перевірте залишок, прив’язку рахунку й незвірені операції.")
    need = _cents(amount)
    if need <= 0 or (already_reserved and _cents(item["reserved"]) < need):
        raise ManagementError("Перевірте резерв заявки.")
    if _cents(item["available"]) < (0 if already_reserved else need):
        raise ManagementError("Недостатньо вільних коштів на вибраному джерелі.")

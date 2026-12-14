"""One pass for direct costs and revenue, one pass for shared costs. No GL writes."""
from collections import Counter, defaultdict
from decimal import Context, Decimal, ROUND_HALF_UP, localcontext

from app.schemas.management import ReportInput


class ManagementError(ValueError):
    """Safe message for the operator."""


OPERATING_COSTS = {"cogs", "administrative", "selling", "other_operating_expenses"}
INCOME = {"revenue", "other_operating_income", "other_income"}
CATEGORIES = OPERATING_COSTS | INCOME | {"other_expenses", "profit_tax"}


def _money(cents):
    sign = "-" if cents < 0 else ""
    return f"{sign}{abs(cents) // 100}.{abs(cents) % 100:02d}"


def _cents(amount):
    with localcontext(Context(prec=48)):
        value = Decimal(amount) * 100
        if not value.is_finite() or value != value.to_integral_value():
            raise ManagementError("Перевірте точність суми в журналі.")
        return int(value)


def _percent(value, revenue):
    if revenue <= 0 or value is None:
        return None
    with localcontext(Context(prec=60, rounding=ROUND_HALF_UP)):
        return format(Decimal(value * 100) / Decimal(revenue), ".2f")


def split_cents(amount, weights):
    """Largest remainders with a stable tie break. Negating the input negates every share."""
    total = sum(weights.values())
    if total <= 0 or any(weight < 0 for weight in weights.values()):
        raise ManagementError("База розподілу відсутня або від’ємна. Перевірте прямі суми або задайте ваги.")
    ratios = {key: divmod(abs(amount) * weight, total) for key, weight in weights.items()}
    parts = {key: q for key, (q, _) in ratios.items()}
    left = abs(amount) - sum(parts.values())
    for key in sorted(ratios, key=lambda i: (-ratios[i][1], i))[:left]:
        parts[key] += 1
    return {key: (-n if amount < 0 else n) for key, n in sorted(parts.items())}


def _summarize(values):
    revenue = values["revenue"]
    gross = revenue - values["cogs"]
    operating = revenue + values["other_operating_income"] - sum(values[k] for k in OPERATING_COSTS)
    before_tax = operating + values["other_income"] - values["other_expenses"]
    contribution = None if values["unclassified_lines"] else revenue - values["variable"]
    totals = {k: values[k] for k in sorted(CATEGORIES | {"variable", "fixed", "unclassified", "indirect"})}
    totals.update(gross_profit=gross, contribution=contribution, operating_profit=operating,
                  profit_before_tax=before_tax, net_profit=before_tax - values["profit_tax"])
    out = {k: _money(v) if v is not None else None for k, v in totals.items()}
    for key in ("gross_profit", "contribution", "operating_profit", "net_profit"):
        out[key + "_pct"] = _percent(totals[key], revenue)
    return out


def _record(bucket, category, amount, behavior, shared):
    bucket[category] += amount
    if category in OPERATING_COSTS:
        bucket[behavior or "unclassified"] += amount
        if not behavior:
            bucket["unclassified_lines"] += 1
    if shared:
        bucket["indirect"] += amount


def _index(spec, lines, centers):
    accounts, exceptions = {}, {}
    ids = {x["journal_line_id"] for x in lines}
    if len(ids) != len(lines):
        raise ManagementError("Повтор рядка журналу.")
    account_ids = {x["account_id"] for x in lines}
    for rule in spec.assignments:
        if any(t.center_id not in centers for t in rule.targets):
            raise ManagementError("Оберіть чинну версію центру цього підприємства.")
        if rule.account_id in account_ids:
            accounts[rule.account_id] = rule
        elif rule.journal_line_id in ids:
            exceptions[rule.journal_line_id] = rule
        else:
            raise ManagementError("Рахунок або рядок відсутній у вибраному періоді.")
    return accounts, exceptions, ids


def _basis(rule, bases):
    if rule.method == "direct":
        return {rule.targets[0].center_id: 1}
    if rule.method == "weights":
        return {t.center_id: t.weight for t in rule.targets}
    return {t.center_id: bases[rule.method][t.center_id] for t in rule.targets}


def analyze(spec: ReportInput, ledger, centers):
    """Build a balanced management view. Only the server may supply lines and centres."""
    lines = ledger["lines"]
    accounts, exceptions, ids = _index(spec, lines, centers)
    bases = {"revenue": Counter(), "direct_cost": Counter()}
    prepared = []
    for line in lines:
        category = line["category"]
        if category not in CATEGORIES or line["kind"] != ("income" if category in INCOME else "expenses"):
            raise ManagementError("Невизначена стаття доходів або витрат.")
        amount = _cents(line["amount"])
        key = line["journal_line_id"]
        # Within one statement, a reversal must cancel the original even with a line override.
        if line["original_line_id"] in ids:
            if key in exceptions:
                raise ManagementError("Задайте центр на вихідному рядку. Сторно повторить його розподіл.")
            key = line["original_line_id"]
        rule = exceptions.get(key, accounts.get(line["account_id"]))
        if rule:
            if (category in OPERATING_COSTS) != bool(rule.behavior):
                raise ManagementError("Вкажіть характер витрат лише для операційних витрат, включно із собівартістю.")
            if rule.method != "direct" and category not in OPERATING_COSTS:
                raise ManagementError("Розподіляти можна тільки операційні витрати.")
            if rule.method == "direct":
                target = rule.targets[0].center_id
                if category in INCOME and centers[target]["kind"] != "profit":
                    raise ManagementError("Для доходу виберіть центр прибутку.")
                if category == "revenue":
                    bases["revenue"][target] += amount
                elif category in OPERATING_COSTS:
                    bases["direct_cost"][target] += amount
        prepared.append((line, rule, amount))

    by_center = defaultdict(Counter)
    by_department = defaultdict(Counter)
    departments = {}
    totals = Counter()
    output = []
    missing = 0
    for line, rule, amount in prepared:
        method = rule.method if rule else None
        behavior = rule.behavior if rule else None
        category = line["category"]
        shared = method not in (None, "direct")
        _record(totals, category, amount, behavior, shared)
        if rule:
            weights = _basis(rule, bases)
            shares = split_cents(amount, weights)
        else:
            missing += 1
            weights, shares = {}, {None: amount}
        if sum(shares.values()) != amount:
            raise ManagementError("Розподіл не збігається із сумою проводки.")
        parts = []
        for center_id, share in shares.items():
            _record(by_center[center_id], category, share, behavior, shared)
            if spec.include_departments:
                dept = centers[center_id]["department"] if center_id else None
                department_id = dept["id"] if dept else None
                departments[department_id] = dept
                _record(by_department[department_id], category, share, behavior, shared)
            weight = weights.get(center_id)
            basis = _money(weight) if method in ("revenue", "direct_cost") else str(weight) if shared else None
            parts.append(dict(center_id=center_id, basis=basis, amount=_money(share)))
        output.append(dict(line, method=method, behavior=behavior, parts=parts))

    for group in (by_center, by_department) if spec.include_departments else (by_center,):
        for key in CATEGORIES | {"variable", "fixed", "unclassified", "indirect"}:
            if sum(bucket[key] for bucket in group.values()) != totals[key]:
                raise ManagementError("Суми за центрами або підрозділами не збігаються з журналом.")
    warnings = list(ledger["warnings"])
    if ledger["draft_count"]:
        warnings.append(f"Непроведені записи не враховано. Кількість — {ledger['draft_count']}.")
    if missing:
        warnings.append(f"Призначте центри для рядків без розподілу. Залишилося {missing}.")
    if not lines:
        warnings.append("За цей період немає проведених доходів і витрат.")
    ordered = lambda keys: sorted(keys, key=lambda k: (k is None, k))
    return dict(
        lines=output, totals=_summarize(totals), warnings=warnings,
        complete=not warnings, reconciled=True, unassigned_lines=missing,
        draft_count=ledger["draft_count"], entry_count=len({x["journal_entry_id"] for x in lines}),
        centers=[dict(center=centers.get(key), totals=_summarize(by_center[key])) for key in ordered(by_center)],
        departments=[dict(department=departments[key], totals=_summarize(by_department[key]))
                     for key in ordered(by_department)],
    )

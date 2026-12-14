"""Ordinary resident, 2026. Project verified differences into the internal RI worksheet."""
from decimal import Decimal, ROUND_HALF_UP

from app.schemas.profit_tax import Calculate
from app.services.profit_tax_rules import ProfitTaxRuleError

# Line numbers of the reference layout. No filing version is selected here.
ROWS = {
    "provision_create": ("2.1.1", "increase", "139.1.1"),
    "provision_use": ("2.2.1", "decrease", "139.1.2"),
    "provision_reduce": ("2.2.1.1", "decrease", "139.1.2"),
    "loss": ("3.2.4", "decrease", "140.4.4"),
    "140.4.8": ("3.2.6", "decrease", "140.4.8"),
    "140.5.16": ("3.1.14", "increase", "140.5.16"),
    "140.6.1": ("3.1.16", "increase", "140.6.1"),
    "140.6.3": ("3.1.17", "increase", "140.6.3"),
}
_LEGACY = {"increase": "increase", "decrease": "decrease", "140.6": "increase"}


def project_ri(data: Calculate, am: dict | None):
    """Use the verified company AM, never user-supplied depreciation totals."""
    if (am is None) != (data.differences_mode == "waiver"):
        raise ProfitTaxRuleError("Перевірте застосовність додатка АМ.")
    rows, unallocated, limits, used, asset_adjustments = {}, [], {}, {}, {}
    totals = {"increase": 0, "decrease": 0}
    assets = {}

    def add(code, side, rule, amount, evidence):
        row = rows.setdefault(code, dict(code=code, side=side, rule=rule, amount="0", sources=[]))
        row["amount"] = str(int(row["amount"]) + amount)
        row["sources"].append(evidence)
        totals[side] += amount

    if am is not None:
        assets = {x["asset_id"]: x for x in am["assets"]}
        if (len(assets) != len(am["assets"]) or set(assets) != {x.asset_id for x in data.assets}
                or am["end"] != data.period_end.isoformat()):
            raise ProfitTaxRuleError("Склад ОЗ або період не збігається з додатком АМ.")
        if assets:
            if not am["a17"] or am["a17"]["tax"] != am["tax_total"]:
                raise ProfitTaxRuleError("Податкова амортизація не збігається з графою 5 А17.")
            ids = sorted(assets)
            add("1.1.1", "increase", "138.1", int(am["book_total"]),
                dict(register="book", asset_ids=ids))
            add("1.2.1", "decrease", "138.2", int(am["tax_total"]),
                dict(register="AM", row="1.2.1", column=5, asset_ids=ids))
        elif int(am["tax_total"]) or int(am["book_total"]):
            raise ProfitTaxRuleError("У додатку АМ є суми без підтверджених об’єктів.")

    for index, item in enumerate(data.adjustments):
        source = item.source.casefold()
        evidence = dict(index=index, **item.model_dump(mode="json", exclude_none=True))
        if item.kind in _LEGACY:
            if assets:
                raise ProfitTaxRuleError("Уточніть вид кожної різниці перед перенесенням амортизації.")
            # Keep v1 estimates readable. Guessing a statutory line would be unsafe.
            unallocated.append(evidence)
            totals[_LEGACY[item.kind]] += item.amount
            continue
        if item.kind == "140.5.16":
            if not item.grant_limit:
                raise ProfitTaxRuleError("Потрібна підтверджена сума бюджетного гранту.")
            if limits.setdefault(source, item.grant_limit) != item.grant_limit:
                raise ProfitTaxRuleError("Для одного договору вказано різні суми гранту.")
            used[source] = used.get(source, 0) + item.amount
            if used[source] > limits[source]:
                raise ProfitTaxRuleError("Витрати за договором перевищують суму бюджетного гранту.")
        if item.kind == "140.6.3":
            asset = assets.get(item.asset_id)
            if not asset:
                raise ProfitTaxRuleError("Для 3.1.17 потрібний залучений об’єкт у складі АМ.")
            value = Decimal(asset["tax_depreciation"]).quantize(Decimal(1), rounding=ROUND_HALF_UP)
            asset_adjustments[item.asset_id] = asset_adjustments.get(item.asset_id, 0) + item.amount
            if asset_adjustments[item.asset_id] > value:
                raise ProfitTaxRuleError("Перевірте податкову амортизацію залученого об’єкта.")
        add(*ROWS[item.kind], item.amount, evidence)
    if sum(asset_adjustments.values()) > (int(am["tax_total"]) if am else 0):
        raise ProfitTaxRuleError("Сума 3.1.17 перевищує враховану податкову амортизацію.")
    inc, dec = totals["increase"], totals["decrease"]
    complete = not unallocated
    return dict(rows=[rows[key] for key in sorted(rows, key=lambda x: tuple(map(int, x.split("."))))],
                increase=str(inc), decrease=str(dec), net=str(inc - dec), complete=complete,
                unallocated=unallocated, totals={"01": str(inc), "02": str(dec), "03": str(inc - dec)}
                if complete else None)

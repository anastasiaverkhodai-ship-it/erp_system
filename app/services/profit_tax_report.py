"""Recompute an internal report from verified, immutable saved snapshots only."""
from copy import deepcopy
from datetime import date
from decimal import Context, Decimal, ROUND_HALF_UP, localcontext
import re

from app.schemas.profit_tax import Calculate
from app.services.profit_tax_am import _events, _project
from app.services.profit_tax_depreciation import _schedule
from app.services.profit_tax_ledger import _classify
from app.services.profit_tax_ri import project_ri
from app.services.profit_tax_rules import (
    QUARTER_ENDS, YEAR_END, YEAR_START, ProfitTaxRuleError, calculate_profit_tax, period_for,
)


_V1 = "UA-standard-2026-v1"
_V2 = "UA-standard-2026-v2"
_ZERO = Decimal("0.00")


def _hash(content):
    # The calling service owns the canonical snapshot encoding.
    from app.services.profit_tax_service import fingerprint
    return fingerprint(content)


def _require(condition, detail="Перевірте цілісність і реквізити чернетки."):
    if not condition:
        raise ProfitTaxRuleError(detail)


def _id(value):
    _require(type(value) is int and 0 < value <= 2147483647)
    return value


def _decimal(value):
    _require(isinstance(value, str) and re.fullmatch(r"(?:0|[1-9][0-9]{0,15})[.][0-9]{2}", value))
    return Decimal(value)


def _revision(record):
    number = _id(record["revision"])
    reason = record["reason"]
    _require(reason is None if number == 1 else isinstance(reason, str) and len(reason.strip()) >= 3)


def _ledger(payload, end):
    lines = payload["lines"]
    _require(isinstance(lines, list))
    account_totals = {"income": _ZERO, "expenses": _ZERO}
    seen, positions, charges = set(), set(), {}
    for line in lines:
        key = _id(line["journal_line_id"])
        journal = _id(line["journal_entry_id"])
        position = (journal, _id(line["line_no"]))
        _require(key not in seen and position not in positions, "У чернетці повторено рядок проводки.")
        seen.add(key)
        positions.add(position)
        _id(line["account_id"])
        if line["reversal_of_id"] is not None:
            _require(_id(line["reversal_of_id"]) != journal)
        _require(YEAR_START <= date.fromisoformat(line["entry_date"]) <= end)
        kind = line["kind"]
        _require(kind in account_totals and kind == _classify(
            line["account_code"], "income" if kind == "income" else "expense"))
        dr, cr = _decimal(line["debit"]), _decimal(line["credit"])
        _require(bool(dr) != bool(cr))
        amount = cr - dr if kind == "income" else dr - cr
        _require(line["amount"] == str(amount), "Знак або сума проводки не збігається з оборотами.")
        account_totals[kind] += amount
        sources = line["sources"]
        _require(isinstance(sources, dict))
        for value in sources.values():
            _id(value)
        if "fixed_asset_depreciation_id" in sources:
            _require(journal not in charges and kind == "expenses")
            charges[journal] = (sources["fixed_asset_depreciation_id"], line["entry_date"], line["amount"])
    for kind, total in account_totals.items():
        _require(_decimal(payload[kind]) == total, "Підсумки доходів або витрат не збігаються з проводками.")
    return charges


def _validate_am(am, data, company_id, charges):
    if data.differences_mode == "waiver":
        _require(am is None)
        return
    end = data.period_end
    assets = am["assets"]
    _require(isinstance(assets, list) and len(assets) == len(data.assets))
    journals, depreciation_ids, openings = {}, set(), set()
    for fact, item in zip(sorted(data.assets, key=lambda x: x.asset_id), assets, strict=True):
        _require(fact.business_use and fact.no_special_rules and _id(item["asset_id"]) == fact.asset_id
                 and _id(item["company_id"]) == company_id and item["end"] == end.isoformat()
                 and item["source"] == fact.source and item["tax_group"] == fact.tax_group)
        opening = _id(item["commissioning_id"])
        _require(opening not in openings)
        openings.add(opening)
        _id(item["purchase_line_id"])
        _id(item["purchase_journal_id"])
        _id(item["commissioning_journal_id"])
        life, schedule = _schedule(
            in_service_date=date.fromisoformat(item["in_service_date"]), end=end,
            tax_group=item["tax_group"], original_cost=_decimal(item["original_cost"]),
            salvage_value=_decimal(item["salvage_value"]), useful_life_months=item["book_life_months"])
        _require(life == _id(item["tax_life_months"]) and isinstance(item["months"], list))
        book = tax = _ZERO
        for month, (when, charge, deduction) in zip(item["months"], schedule, strict=True):
            dep_id = _id(month["depreciation_id"])
            _require(dep_id not in depreciation_ids and month["period_end"] == when.isoformat()
                     and month["book"] == str(charge) and month["tax"] == str(deduction),
                     "Не збігається помісячний розрахунок амортизації.")
            depreciation_ids.add(dep_id)
            journals[_id(month["journal_id"])] = (dep_id, when.isoformat(), str(charge))
            book += charge
            tax += deduction
        _require(item["book_depreciation"] == str(book) and item["tax_depreciation"] == str(tax)
                 and item["difference"] == str(book - tax), "Не збігаються підсумки амортизації ОЗ.")
    _events(assets)  # Reject duplicate purchase lines and double-used journals.
    # Accounts 23 and 91 are not direct P&L rows. Their postings were checked
    # against the full register before saving. Check every direct cost here.
    _require(all(journals.get(key) == value for key, value in charges.items()),
             "Проводка амортизації не збігається з АМ.")
    _require(_hash(am) == _hash(_project(company_id, end, assets)), "Рядки АМ не відповідають карткам ОЗ.")


def _differences(payload, data, charges, *, legacy, historical):
    if legacy:
        # Version 1 predates structured RI and AM. Reconcile only the two
        # recorded directions. Never manufacture a historical annex or line.
        _require("am" not in payload and "ri" not in payload and "assets" not in payload["input"])
        changes = data.adjustments
        plus = {"increase", "140.5.16", "140.6"}
        minus = {"decrease", "loss", "140.4.8"}
        _require(all(x.kind in plus | minus and x.asset_id is None and x.grant_limit is None
                     for x in changes))
        return (sum(x.amount for x in changes if x.kind in plus),
                sum(x.amount for x in changes if x.kind in minus))
    _require(_hash(data.model_dump(mode="json")) == _hash(payload["input"]))
    _validate_am(payload["am"], data, payload["company_id"], charges)
    expected = project_ri(data, payload["am"])
    _require(_hash(expected) == _hash(payload["ri"]), "Порушено зв’язок між РІ, АМ і первинними даними.")
    _require(historical or expected["complete"], "Розподіліть усі різниці за рядками РІ.")
    return int(expected["increase"]), int(expected["decrease"])


def verify_snapshot(view, *, historical=False):
    payload = view["payload"]
    _require(_hash(payload) == view["digest"], "Контрольна сума чернетки не збігається.")
    legacy = historical and payload["rules"] == _V1
    _require((legacy or payload["rules"] == _V2) and payload["kind"] == "internal"
             and payload["official_generation"] == "BLOCKED", "Потрібна підтримана версія внутрішньої чернетки.")
    _id(view["id"])
    _revision(view)
    profile = payload["profile"]
    _revision(profile)
    data = Calculate.model_validate(payload["input"])
    end = data.period_end
    prior = _decimal(profile["prior_income"])
    start, frequency = period_for(end=end, prior_income=prior)
    periods = QUARTER_ENDS if frequency == "quarterly" else (YEAR_END,)
    _require(_id(payload["company_id"]) == _id(profile["company_id"])
             and _id(payload["profile_id"]) == _id(profile["id"]) == data.profile_id
             and profile["regime"] == "standard_resident" and profile["tax_year"] == end.year
             and profile["frequency"] == frequency and profile["periods"] == [x.isoformat() for x in periods]
             and isinstance(profile["source"], str) and len(profile["source"].strip()) >= 3
             and isinstance(payload["company_name"], str) and payload["company_name"].strip()
             and payload["period_start"] == start.isoformat() and payload["period_end"] == end.isoformat(),
             "Реквізити підприємства, профілю або періоду не збігаються.")
    _require((end == periods[0]) == (data.previous_draft_id is None)
             and data.previous_draft_id != view["id"])
    charges = _ledger(payload, end)
    inc, dec = _differences(payload, data, charges, legacy=legacy, historical=historical)
    _require(payload["increase"] == str(inc) and payload["decrease"] == str(dec))
    previous_tax = payload["previous_tax"]
    _require(isinstance(previous_tax, str) and re.fullmatch(r"0|[1-9][0-9]{0,15}", previous_tax))
    income = _decimal(payload["income"])
    result = calculate_profit_tax(
        end=end, prior_income=prior, income=income, expenses=_decimal(payload["expenses"]),
        differences_mode=data.differences_mode, increase=Decimal(inc), decrease=Decimal(dec),
        previous_tax=Decimal(previous_tax))
    _require(payload["result"] == {k: str(v) for k, v in result.items()},
             "Підсумок податку не відповідає перевіреній базі.")
    expected = {
        "01": str(income.quantize(Decimal(1))),
        "02": str(result["financial_result"].quantize(Decimal(1)) or 0),
        "03": str(inc - dec), "04": str(result["taxable_result"]),
        "06": str(result["tax"]), "17": str(result["tax"]),
        "18": previous_tax, "19": str(result["tax_due"]),
    }
    _require(payload["indicators"] == expected, "Не збігаються контрольні рядки податку.")
    return payload


def _values(payload, annexes):
    result = {("main", key, "amount"): value for key, value in payload["indicators"].items()}
    if annexes:
        for row in payload["ri"]["rows"]:
            result["RI", row["code"], "amount"] = row["amount"]
        for code, amount in payload["ri"]["totals"].items():
            result["RI", code, "amount"] = amount
        am = payload["am"]
        if am and am["a17"]:
            for row in [*am["rows"], am["a17"]]:
                for field in ("opening", "closing", "tax"):
                    result["AM", row["code"], field] = row[field]
            result["AM", "1.2.1", "tax"] = am["tax_total"]
    return result


def _report(view, previous):
    payload = verify_snapshot(view)
    _require((previous is None) == (view["revision"] == 1), "Перевірте наявність попередньої версії.")
    report = {key: payload[key] for key in ("kind", "official_generation", "rules", "company_id",
              "company_name", "period_start", "period_end", "profile_id", "indicators", "ri", "am")}
    report.update(draft_id=view["id"], revision=view["revision"], reason=view["reason"],
                  digest=view["digest"], previous=None, changes=[], compared_sections=[])
    if previous is not None:
        old = verify_snapshot(previous, historical=True)
        _require(previous["revision"] + 1 == view["revision"] and previous["id"] != view["id"]
                 and previous["digest"] != view["digest"]
                 and all(old[key] == payload[key] for key in ("company_id", "period_start", "period_end")),
                 "Потрібна попередня версія чернетки цього підприємства за той самий період.")
        report["previous"] = dict(draft_id=previous["id"], revision=previous["revision"],
                                  digest=previous["digest"], rules=old["rules"])
        annexes = old["rules"] == _V2 and old["ri"]["complete"]
        report["compared_sections"] = ["main", "RI", "AM"] if annexes else ["main"]
        before, after = _values(old, annexes), _values(payload, annexes)
        for key in sorted(before.keys() | after.keys()):
            left, right = before.get(key), after.get(key)
            if left != right:
                section, code, field = key
                report["changes"].append(dict(section=section, code=code, field=field,
                    previous=left, current=right, delta=str(int(right or 0) - int(left or 0))))
    report["report_digest"] = _hash(report)
    return deepcopy(report)


def build_report(view, *, previous=None):
    """The caller checks access and replays the current draft against live sources."""
    try:
        with localcontext(Context(prec=32, rounding=ROUND_HALF_UP)):
            return _report(view, previous)
    except ProfitTaxRuleError:
        raise
    except (ValueError, KeyError, TypeError, AttributeError, ArithmeticError, RecursionError):
        raise ProfitTaxRuleError("Перевірте повноту даних та структуру збереженої чернетки.") from None

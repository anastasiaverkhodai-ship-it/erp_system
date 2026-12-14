"""Annual plans and rolling estimates. Independent measures, no fictitious P&L."""
from decimal import Context, Decimal, ROUND_HALF_UP, localcontext
import re

from app.schemas.budget import METRICS, PlanInput
from app.services.management_analysis import ManagementError


MEASURES = METRICS + ("net_flow",)


def _cents(value):
    if not isinstance(value, str) or not re.fullmatch(r"-?[0-9]+(?:[.][0-9]{1,2})?", value):
        raise ManagementError("Перевірте суми за місяць.")
    whole, _, part = value.lstrip("-").partition(".")
    return (-1 if value.startswith("-") else 1) * (int(whole) * 100 + int(part.ljust(2, "0")))


def _uah(value):
    if value is None:
        return None
    return ("-" if value < 0 else "") + f"{abs(value) // 100}.{abs(value) % 100:02d}"


def _measures(row):
    values = {k: _cents(row[k]) for k in METRICS}
    values["net_flow"] = values["cash_in"] - values["cash_out"]
    return values


def _display(values):
    return {k: _uah(v) for k, v in values.items()}


def canonical(data: PlanInput):
    """No client-supplied totals, ids or derived values in the plan."""
    return dict(year=data.year, scenario=data.scenario, opening_cash=_uah(_cents(data.opening_cash)),
                months=[dict(month=m.month, **{k: _uah(_cents(getattr(m, k))) for k in METRICS})
                        for m in data.months])


def preview(plan):
    opening = balance = _cents(plan["opening_cash"])
    totals = dict.fromkeys(MEASURES, 0)
    months, gaps = [], []
    for row in plan["months"]:
        values = _measures(row)
        before = balance
        balance += values["net_flow"]
        if balance < 0:
            gaps.append(row["month"])
        for k, value in values.items():
            totals[k] += value
        months.append(dict(month=row["month"], **_display(values),
                           opening_cash=_uah(before), closing_cash=_uah(balance)))
    return dict(year=plan["year"], scenario=plan["scenario"], opening_cash=_uah(opening), months=months,
                totals=dict(**_display(totals), opening_cash=_uah(opening), closing_cash=_uah(balance)),
                deficit_months=gaps)


def _comparison(target, actual, estimate):
    diff = None if actual is None else actual - target
    pct = None
    if target and diff is not None:
        # A smaller cash deficit must have a positive delta even for a negative base.
        with localcontext(Context(prec=60, rounding=ROUND_HALF_UP)):
            pct = format(Decimal(diff * 100) / abs(target), ".2f")
            if pct == "-0.00":
                pct = "0.00"
    return dict(plan=_uah(target), actual=_uah(actual), variance=_uah(diff),
                variance_pct=pct, forecast=_uah(estimate))


def compare(plan, actuals, through):
    """Review current postings against one named, immutable revision."""
    rows = actuals["months"]
    if not 1 <= through <= 12 or [r["month"] for r in rows] != list(range(1, through + 1)):
        raise ManagementError("Послідовність місяців не збігається з вибраним періодом.")
    columns = {k: dict.fromkeys(MEASURES, 0) for k in ("year", "target", "actual", "forecast")}
    warnings = list(actuals["warnings"])
    balance = _cents(plan["opening_cash"])
    months, gaps, unavailable = [], [], []
    for row in plan["months"]:
        n = row["month"]
        source = rows[n - 1] if n <= through else None
        notes = list(source["warnings"]) if source else []
        available = source is not None and source["available"] is True
        if source and not available:
            unavailable.append(n)
            notes.append(f"Місяць {n:02d}. Факт неповний, у прогнозі залишено план.")
        warnings.extend(notes)
        targets = _measures(row)
        observed = _measures(source) if available else None
        # The seven budgets are independent series. Cash is driven only by cash movements.
        projected = observed if available else targets
        metrics = {}
        for k in MEASURES:
            columns["year"][k] += targets[k]
            if source:
                columns["target"][k] += targets[k]
            if available:
                columns["actual"][k] += observed[k]
            columns["forecast"][k] += projected[k]
            metrics[k] = _comparison(targets[k], observed[k] if available else None, projected[k])
        balance += projected["net_flow"]
        if balance < 0:
            gaps.append(n)
        months.append(dict(month=n, metrics=metrics, warnings=notes, available=available,
                           forecast_closing_cash=_uah(balance)))
    totals = {}
    for k in MEASURES:
        result = _comparison(columns["target"][k], None if unavailable else columns["actual"][k],
                             columns["forecast"][k])
        result["plan_to_date"] = result["plan"]
        result["plan"] = _uah(columns["year"][k])
        totals[k] = result
    return dict(through=through, months=months, totals=totals, sources=actuals["sources"],
                forecast_closing_cash=_uah(balance), forecast_deficit_months=gaps,
                unavailable_months=unavailable, warnings=list(dict.fromkeys(warnings)))

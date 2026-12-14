"""One typed report projection for the interactive viewer and all exports."""
from decimal import Decimal as D, ROUND_HALF_UP, localcontext

from app.services.management_analysis import ManagementError


ZERO = D("0.00")
MAX_ROWS = 10000


def money(value):
    if value is None:
        return None
    with localcontext() as ctx:
        ctx.prec = 48
        amount = D(value).quantize(D("0.01"), rounding=ROUND_HALF_UP)
        return format(amount or ZERO, ".2f")


def row(values, details=None):
    return dict(values=values, details=details or {})


def metric(label, value, unit="грн"):
    return dict(label=label, value=value, unit=unit)


def report(columns, rows, metrics, warnings=()):
    if len(rows) > MAX_ROWS:
        raise ManagementError("Понад 10 000 рядків. Уточніть період або фільтри. Звіт не скорочено.")
    keys = [k for k, _, _ in columns]
    if len(set(keys)) != len(keys) or any(set(item["values"]) != set(keys) for item in rows):
        raise ManagementError("Перевірте склад колонок і джерела даних.")
    return dict(columns=[dict(key=k, label=label, type=t) for k, label, t in columns],
                rows=rows, metrics=metrics, warnings=list(dict.fromkeys(warnings)))

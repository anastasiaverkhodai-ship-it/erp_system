"""UA 2026 corporate income tax preview for a full-year standard resident.

The caller verifies the taxpayer's status, evidence for the waiver and the
permitted differences. This module has no database, posting or filing effects.
"""
from datetime import date
from decimal import Context, Decimal, ROUND_HALF_UP, localcontext


YEAR_START = date(2026, 1, 1)
YEAR_END = date(2026, 12, 31)
QUARTER_ENDS = (date(2026, 3, 31), date(2026, 6, 30), date(2026, 9, 30), YEAR_END)
INCOME_LIMIT = Decimal("40000000.00")
RATE = Decimal("0.18")
_KOPIIKA = Decimal("0.01")
_HRYVNIA = Decimal("1")


class ProfitTaxRuleError(ValueError):
    """A safe message for the accountant, without SQL or user data."""


def _amount(value: Decimal, label: str, *, whole: bool = False) -> Decimal:
    """Do not round user input into eligibility or silently truncate cents."""
    if (not isinstance(value, Decimal) or not value.is_finite()
            or value < 0 or value >= Decimal("1e16")):
        raise ProfitTaxRuleError(f"{label} має бути невід’ємною сумою у межах формату ERP.")
    with localcontext(Context(prec=32, rounding=ROUND_HALF_UP)):
        amount = value.quantize(_HRYVNIA if whole else _KOPIIKA)
    if amount != value:
        units = "у цілих гривнях" if whole else "з точністю до копійки"
        raise ProfitTaxRuleError(f"{label} потрібно вказати {units}.")
    return amount.copy_abs()


def period_for(*, end: date, prior_income: Decimal) -> tuple[date, str]:
    """PCU 137.4 and 137.5(в). The 2025 amount controls only reporting frequency."""
    if type(end) is not date or end not in QUARTER_ENDS:
        raise ProfitTaxRuleError("Оберіть останній день звітного кварталу або року за 2026 рік.")
    prior = _amount(prior_income, "Дохід за 2025 рік")
    if prior <= INCOME_LIMIT:
        if end != YEAR_END:
            raise ProfitTaxRuleError("За підтвердженим доходом 2025 року доступний лише річний період.")
        return YEAR_START, "annual"
    return YEAR_START, "quarterly"


def calculate_profit_tax(
    *, end: date, prior_income: Decimal, income: Decimal, expenses: Decimal,
    differences_mode: str, increase: Decimal, decrease: Decimal, previous_tax: Decimal,
) -> dict[str, Decimal | str]:
    """Compute cumulative ordinary tax and the signed change for this period.

    Inputs include confirmed year-to-date difference totals in whole UAH.
    Under a documented waiver these still include any mandatory exceptions.
    Previous tax is the corrected cumulative liability for the previous return
    of this year. A negative change does not constitute a refund or a payment.
    """
    _, frequency = period_for(end=end, prior_income=prior_income)
    income = _amount(income, "Дохід за період")
    expenses = _amount(expenses, "Витрати за період")
    increase = _amount(increase, "Збільшення за різницями", whole=True)
    decrease = _amount(decrease, "Зменшення за різницями", whole=True)
    previous_tax = _amount(previous_tax, "Податок за попередній період", whole=True)
    if (frequency == "annual" or end == QUARTER_ENDS[0]) and previous_tax:
        raise ProfitTaxRuleError("Для першого звітного періоду попередній податок цього року дорівнює нулю.")
    if differences_mode not in ("all", "waiver"):
        raise ProfitTaxRuleError("Укажіть підтверджений порядок застосування податкових різниць.")
    # PCU 134.1.1 uses current annual income, independently of the 2025 test.
    if differences_mode == "waiver" and (end != YEAR_END or income > INCOME_LIMIT):
        raise ProfitTaxRuleError("Незастосування різниць можливе лише за рік з доходом до 40 млн грн включно.")

    with localcontext(Context(prec=32, rounding=ROUND_HALF_UP)):
        result = income - expenses
        taxable = result.quantize(_HRYVNIA) + increase - decrease
        tax = (max(Decimal(0), taxable) * RATE).quantize(_HRYVNIA)
        return {
            "frequency": frequency,
            "financial_result": result,
            "taxable_result": taxable,
            "rate": RATE,
            "tax": tax,
            "tax_due": tax - previous_tax,
        }

"""Mixed severance previews need complete dated attribution before summing taxes."""
from datetime import date
from decimal import Decimal as D
from types import SimpleNamespace as Row

import pytest

from app.services.payroll_severance_mixed_financial_snapshot import (
    SeveranceFinancialSourceError,
    _require_mixed_source_coverage,
)


def sources():
    ordinary = (Row(id=1, amount=D("400")), Row(id=2, amount=D("640")))
    severance = Row(id=3, amount=D("12000"))
    start, end = date(2026, 9, 1), date(2026, 9, 30)
    taxes, links = [], []
    for component in ("personal_income_tax", "military_levy", "unified_social_contribution"):
        for group in (ordinary, (severance,)):
            tax = Row(id=len(taxes) + 1, component=component,
                      gross_base_amount=sum(item.amount for item in group),
                      rate_effective_from=start, rate_effective_to=end)
            taxes.append(tax)
            links.extend(Row(statutory_line_id=tax.id, payroll_calculation_line_id=item.id,
                             income_effective_from=start, income_effective_to=end,
                             source_amount=item.amount) for item in group)
    return [*ordinary, severance], taxes, links


def test_salary_and_minimum_wage_share_a_row_separate_from_severance():
    income, taxes, links = sources()
    _require_mixed_source_coverage(income, taxes[::-1], links[::-1])


@pytest.mark.parametrize("defect", [
    "legacy_unlinked", "missing_zero_usc_source", "unrelated_income", "unrelated_tax",
    "duplicate_line", "overlapping_split", "shift_income", "shift_tax", "outside_policy",
])
def test_multiline_source_tampering_is_rejected(defect):
    income, taxes, links = sources()
    if defect == "legacy_unlinked":
        links.clear()
    elif defect == "missing_zero_usc_source":
        links.pop()
    elif defect == "unrelated_income":
        links[0].payroll_calculation_line_id = 999
    elif defect == "unrelated_tax":
        links[0].statutory_line_id = 999
    elif defect == "duplicate_line":
        taxes.append(taxes[0])
    elif defect == "overlapping_split":
        links[0].source_amount /= 2
        links.append(Row(**vars(links[0])))
    elif defect == "shift_income":
        links[0].source_amount -= D("0.01")
        links[1].source_amount += D("0.01")
    elif defect == "shift_tax":
        taxes[0].gross_base_amount -= D("0.01")
        taxes[1].gross_base_amount += D("0.01")
    elif defect == "outside_policy":
        links[0].income_effective_from = date(2026, 8, 31)
    else:
        pytest.fail("unknown defect")
    with pytest.raises(SeveranceFinancialSourceError):
        _require_mixed_source_coverage(income, taxes, links)

"""Projection boundaries using synthetic journal rows, without a database."""
from datetime import date
from decimal import Decimal
from types import SimpleNamespace

import pytest
from sqlalchemy.dialects import postgresql

from app.models.journal_entry import JournalEntryStatus
from app.services.budget_actuals import ManagementLedgerError, _METRICS, _project, _query, read_actuals
from app.services.chart_of_accounts_template_types import ChartOfAccountsTemplateType
from app.services.ukrainian_chart_synthetic_metadata import get_ukrainian_synthetic_account_metadata


_START, _END = date(2024, 2, 1), date(2024, 2, 29)
_KEYS = tuple(_query(10, _START, _END).selected_columns.keys())


def _entry(*pairs, **heads):
    rows = []
    for pos, (code, value) in enumerate(pairs, 1):
        amount = Decimal(value)
        meta = get_ukrainian_synthetic_account_metadata(
            template_type=ChartOfAccountsTemplateType.GENERAL_291, code=code[:2])
        values = dict.fromkeys(_KEYS)
        values.update(id=7, line_id=50 + pos, line_no=pos, code=code, account_type=meta.account_type,
                      entry_date=_END, account_id=10 + pos, posted_at=_END, debit=max(amount, Decimal(0)),
                      credit=max(-amount, Decimal(0)), status=JournalEntryStatus.POSTED, paired=False,
                      original_count=0, severance=False)
        if heads.get("reversal_of_id"):
            values.update(original_count=len(pairs), matched_line=20 + pos)
        values.update(heads)
        rows.append(SimpleNamespace(**values, _mapping=values))
    return rows


def _month(rows):
    return _project(rows, 2024, 2, {1: (date(2024, 1, 1), date(2024, 1, 31)), 2: (_START, _END)},
                    {})["months"][-1]


@pytest.mark.parametrize("dr,cr,expected", [
    ("361", "702", {"sales": "12.03"}), ("704", "361", {"sales": "-12.03"}),
    ("702", "641", {"sales": "-12.03"}), ("641", "704", {"sales": "12.03"}),
    ("201", "631", {"purchases": "12.03"}), ("22", "685", {"purchases": "12.03"}),
    ("281", "311", {"purchases": "12.03", "cash_out": "12.03"}),
    ("631", "281", {"purchases": "-12.03"}), ("371", "281", {"purchases": "-12.03"}),
    ("92", "661", {"opex": "12.03", "payroll": "12.03"}),
    ("23", "66", {"payroll": "12.03"}), ("661", "92", {"opex": "-12.03", "payroll": "-12.03"}),
    ("93", "631", {"opex": "12.03"}), ("94", "311", {"opex": "12.03", "cash_out": "12.03"}),
    ("92", "65", {"opex": "12.03"}), ("661", "641", {}),
    ("66", "311", {"cash_out": "12.03"}), ("301", "361", {"cash_in": "12.03"}),
    ("152", "631", {"capex": "12.03"}), ("631", "152", {"capex": "-12.03"}),
    ("15", "201", {"capex": "12.03"}), ("153", "301", {"capex": "12.03", "cash_out": "12.03"}),
    ("104", "152", {}), ("151", "152", {}), ("301", "311", {}), ("333", "301", {}),
    ("311", "333", {}), ("281", "902", {}), ("281", "201", {}), ("902", "281", {}),
    ("286", "631", {}), ("285", "631", {}), ("644", "631", {}), ("371", "631", {}),
    ("98", "641", {}), ("361", "71", {}), ("641", "311", {"cash_out": "12.03"}),
])
def test_direction_metrics_and_matching_reversal(dr, cr, expected):
    direct = _month(_entry((dr, "12.03"), (cr, "-12.03")))
    reverse = _month(_entry((dr, "-12.03"), (cr, "12.03"), reversal_of_id=2))
    assert direct["available"] and reverse["available"]
    assert {k: direct[k] for k in _METRICS if direct[k] != "0.00"} == expected
    assert all(Decimal(direct[k]) == -Decimal(reverse[k]) for k in _METRICS)


@pytest.mark.parametrize("fields", [{"payroll_calculation_id": 17}, {"severance": True}])
def test_linked_gross_includes_tax_and_sick_leave_excludes_employer_usc(fields):
    result = _month(_entry(("92", "80"), ("94", "2"), ("378", "18"), ("92", "22"),
                           ("66", "-77"), ("64", "-18"), ("64", "-5"), ("65", "-22"), **fields))
    assert result["available"] and result["payroll"] == "100.00" and result["opex"] == "104.00"
    result = _month(_entry(("92", "-10"), ("66", "7.70"), ("64", "2.30"), **fields))
    assert result["available"] and result["payroll"] == "-10.00" and result["opex"] == "-10.00"
    reclass = _month(_entry(("64", "1.25"), ("66", "-1.25"), **fields))
    assert reclass["available"] and reclass["payroll"] == "0.00"


def test_manual_withholding_matches_but_independent_tax_is_not_added_to_gross():
    result = _month(_entry(("92", 100), ("661", -100), ("661", 18), ("641", -18)))
    assert result["available"] and result["payroll"] == "100.00"
    separate = _month(_entry(("92", 100), ("661", -100), ("92", 20), ("641", -20)))
    assert not separate["available"] and separate["warnings"]


@pytest.mark.parametrize("key", ["purchase_value_correction_fifo_impact_event_id",
                                  "purchase_value_correction_ma_replay_event_id"])
def test_signed_purchase_correction_after_issue(key):
    result = _month(_entry(("631", "4.20"), ("902", "-4.20"), **{key: 42}))
    assert result["available"] and result["purchases"] == "-4.20"
    normal = _month(_entry(("281", "4.20"), ("631", "-4.20"), **{key: 42}))
    assert normal["purchases"] == "4.20"
    with pytest.raises(ManagementLedgerError):
        _month(_entry(("281", "4.20"), ("311", "-4.20"), **{key: 42}))


@pytest.mark.parametrize("code,key", [("201", "purchases"), ("152", "capex")])
def test_input_vat_excluded_both_directions(code, key):
    direct = _month(_entry((code, 100), ("644", 20), ("631", -120)))
    refund = _month(_entry((code, -100), ("644", -20), ("631", 120)))
    assert direct["available"] and refund["available"]
    assert direct[key] == "100.00" and refund[key] == "-100.00"


@pytest.mark.parametrize("pairs", [
    (("702", 15), ("791", -15)), (("361", 15), ("705", -15)),
    (("20", 10), ("631", -8), ("281", -2)), (("15", 10), ("641", -10)),
    (("92", 25), ("66", -22), ("311", -3)),
    (("301", 15), ("311", -10), ("92", 5), ("361", -10)),
])
def test_mixed_or_unsupported_movements_never_silent(pairs):
    result = _month(_entry(*pairs))
    assert not result["available"] and result["warnings"]


def test_incomplete_vat_prevents_comparison_until_reconciled():
    sale = _entry(("361", 120), ("702", -120), sales_recognition_event_id=7, sale_gross=Decimal(120),
                  sale_allocation=44, sale_vat=Decimal(20), sale_currency="UAH")
    assert not _month(sale)["available"]
    tax = _entry(("702", 20), ("641", -20), id=8, tax_recognition_event_id=9,
                 tax_currency="UAH", tax_allocation=44, tax_amount=Decimal(20))
    assert _month(sale + tax)["available"] and _month(sale + tax)["sales"] == "100.00"
    with pytest.raises(ManagementLedgerError):
        _month(_entry(("361", 120), ("702", -120), sales_recognition_event_id=7,
                      sale_gross=Decimal(120), sale_allocation=44, sale_vat=Decimal(20), sale_currency="EUR"))


def test_opening_exclusion_incomplete_period_and_leap_month():
    result = _month(_entry(("311", 99), ("44", -99), opening_balance_id=1))
    assert result["available"] and result["cash_in"] == "0.00"
    incomplete = _project([], 2024, 2, {2: (_START, date(2024, 2, 28))}, {})
    assert all(not m["available"] for m in incomplete["months"])
    assert _month([])["available"]


@pytest.mark.parametrize("case", ["missing", "unbalanced", "account", "currency_role", "reversal",
                                  "duplicate", "typed_payroll", "source"])
def test_bad_structure_refused(case):
    rows = _entry(("361", 15), ("702", -15))
    if case == "missing":
        rows.pop()
    elif case == "unbalanced":
        rows[0].debit += Decimal("0.01")
    elif case == "account":
        rows[1].code = None
    elif case == "currency_role":
        rows[1].account_type = "asset"
    elif case == "reversal":
        rows = _entry(("361", 15), ("702", -15), reversal_of_id=5)
        rows[1].matched_line = None
    elif case == "duplicate":
        rows[1].line_id = rows[0].line_id
    elif case == "typed_payroll":
        rows = _entry(("361", 15), ("702", -15), payroll_calculation_id=9)
    else:
        rows[0]._mapping["document_id"] = 500
    with pytest.raises(ManagementLedgerError):
        _month(rows)


@pytest.mark.asyncio
@pytest.mark.parametrize("args", [(0, 2026, 2), (1, 2026, 0), (1, 2026, 13), (True, 2026, 1),
                                  (1, "2026", 1), (1, 2026, False), (1, 10000, 1)])
async def test_invalid_cutoff_never_queries_database(args):
    with pytest.raises(ManagementLedgerError):
        await read_actuals(None, *args)


def test_scoped_gl_and_severance_no_sensitive_fields():
    sql = str(_query(1, _START, _END).compile(dialect=postgresql.dialect()))
    assert "journal_entries.company_id =" in sql and "journal_entries.year_end_closing_id IS NULL" in sql
    assert "payroll_severance_adjustment_journals.company_id = journal_entries.company_id" in sql
    assert not any(token in sql for token in ("created_by", "description", "employee_id", "password_hash"))

"""Isolated projection of synthetic ledger rows. No database or credentials required."""
from datetime import date
from decimal import Decimal
from types import SimpleNamespace

import pytest
from sqlalchemy.dialects import postgresql

from app.models.journal_entry import JournalEntry, JournalEntryStatus
from app.services.management_ledger import _collect, _SCOPED, _statement, ManagementLedgerError


_DAY = date(2026, 3, 5)
_COLUMNNAMES = tuple(_statement(1, _DAY, _DAY).selected_columns.keys())


def _row(i, pos, code, role, debit, credit, **changes):
    values = dict.fromkeys(_COLUMNNAMES)
    values.update(id=i, line_id=i * 10 + pos, line_no=pos, code=code, account_type=role,
                  entry_date=_DAY, account_id=i * 100 + pos, posted_at=_DAY,
                  debit=Decimal(debit), credit=Decimal(credit), status=JournalEntryStatus.POSTED,
                  paired=False, original_count=0)
    values.update(changes)
    return SimpleNamespace(**values, _mapping=values)


def _pair(i, amount, code="702", role="income", **fields):
    # Positive credit or negative debit on the P&L account.
    cr, dr = max(Decimal(amount), 0), max(-Decimal(amount), 0)
    return [_row(i, 1, "361", "asset", cr, dr, **fields),
            _row(i, 2, code, role, dr, cr, **fields)]


@pytest.mark.parametrize("role,code,category,signed", [
    ("income", "701", "revenue", "20.10"),
    ("income", "704", "revenue", "20.10"),
    ("income", "713", "other_operating_income", "20.10"),
    ("income", "721", "other_income", "20.10"),
    ("income", "732", "other_income", "20.10"),
    ("income", "746", "other_income", "20.10"),
    ("expense", "901", "cogs", "-20.10"),
    ("expense", "92", "administrative", "-20.10"),
    ("expense", "93", "selling", "-20.10"),
    ("expense", "949", "other_operating_expenses", "-20.10"),
    ("expense", "951", "other_expenses", "-20.10"),
    ("expense", "96", "other_expenses", "-20.10"),
    ("expense", "976", "other_expenses", "-20.10"),
    ("expense", "981", "profit_tax", "-20.10"),
])
def test_account_families_signed_corrections_and_no_personal_columns(role, code, category, signed):
    lines, warnings = _collect(_pair(7, "20.10", code, role, document_id=2, verified_document_id=2))
    assert not warnings
    assert lines == [dict(journal_entry_id=7, journal_line_id=72, entry_date="2026-03-05", line_no=2,
                          reversal_of_id=None, original_line_id=None, account_id=702, account_code=code,
                          debit="0.00", credit="20.10", kind="income" if role == "income" else "expenses",
                          category=category, amount=signed, sources={"document_id": 2})]


@pytest.mark.parametrize("role,code", [
    ("income", "705"), ("income", "76"), ("expense", "99"), ("expense", "70"),
    ("asset", "98"), ("income", "90"), ("expense", "811"), ("expense", "91"),
])
def test_unresolved_or_transit_lines_are_flagged_without_double_counting(role, code):
    lines, warnings = _collect(_pair(1, "0.01", code, role))
    assert not lines and len(warnings) == 1


def test_vat_separate_posting_bridge_and_return_reconcile_by_source():
    sale = _pair(1, "1200.00", sales_recognition_event_id=7, sale_allocation=9,
                 sale_gross=Decimal("1200.00"), sale_vat=Decimal("200.00"), sale_currency="UAH")
    tax = _pair(2, "-100.00", tax_recognition_event_id=8, tax_currency="UAH",
                tax_allocation=9, tax_amount=Decimal("100"))
    bridge = _pair(3, "-100.00", vat_advance_bridge_event_id=9, bridge_currency="UAH",
                   bridge_allocation=9, bridge_amount=Decimal("100"))
    returned = _pair(4, "-120", "704", sales_return_recognition_event_id=10, return_currency="UAH",
                     return_vat=Decimal("20"), return_gross=Decimal("120"))
    correction = _pair(5, "20", "704", tax_invoice_correction_line_id=11, corrected_return=10,
                       correction_kind="sales_return", correction_delta=Decimal("-20"))
    lines, warnings = _collect(sale + tax + bridge + returned + correction)
    assert not warnings and sum(Decimal(row["amount"]) for row in lines) == Decimal("900")
    assert [r["sources"] for r in lines] == [
        {"sales_recognition_event_id": 7}, {"tax_recognition_event_id": 8},
        {"vat_advance_bridge_event_id": 9}, {"sales_return_recognition_event_id": 10},
        {"tax_invoice_correction_line_id": 11},
    ]
    with pytest.raises(ManagementLedgerError):
        _collect(sale + tax + bridge + returned)
    bridge[0].bridge_allocation = 99
    with pytest.raises(ManagementLedgerError):
        _collect(sale + tax + bridge)


@pytest.mark.parametrize("overrides", [
    dict(sales_recognition_event_id=5, sale_allocation=6, sale_currency="USD",
         sale_gross=Decimal("1"), sale_vat=Decimal("0")),
    dict(sales_recognition_event_id=5, sale_allocation=6, sale_currency="UAH",
         sale_gross=Decimal("1.01"), sale_vat=Decimal("0")),
    dict(tax_recognition_event_id=9, tax_currency="EUR", tax_amount=Decimal("1"), tax_allocation=9),
    dict(vat_advance_bridge_event_id=9, bridge_currency="UAH", bridge_amount=Decimal("1.01"), bridge_allocation=9),
    dict(tax_invoice_correction_line_id=10, correction_kind="sales_value_correction", correction_delta=Decimal("1")),
    dict(tax_invoice_correction_line_id=4, correction_kind="sales_return", correction_delta=Decimal("-1")),
    dict(sales_return_recognition_event_id=8, return_currency="UAH",
         return_gross=Decimal("1"), return_vat=Decimal("0")),
])
def test_source_amount_currency_or_direction_never_silently_substituted(overrides):
    with pytest.raises(ManagementLedgerError):
        _collect(_pair(1, "1.00", **overrides))


@pytest.mark.parametrize("fault", [
    dict(code=None), dict(account_id=None), dict(debit=Decimal("NaN")),
    dict(debit=Decimal("Infinity")), dict(credit=Decimal("10.01")),
    dict(debit=Decimal(5), credit=Decimal(15)), dict(line_no=1), dict(line_id=11),
])
def test_missing_foreign_duplicate_or_unbalanced_rows_abort(fault):
    pair = _pair(1, "10.00")
    for field, value in fault.items():
        setattr(pair[-1], field, value)
    with pytest.raises(ManagementLedgerError):
        _collect(pair)


def test_opening_balance_cannot_be_taken_as_operating_turnover():
    lines, warnings = _collect(_pair(7, "5.00", opening_balance_id=8))
    assert not lines and warnings
    assert _collect(_pair(8, "10.00", "441", "equity", opening_balance_id=9)) == ([], set())


@pytest.mark.parametrize("overrides", [
    dict(posted_at=None), dict(paired=True), dict(status=JournalEntryStatus.REVERSED),
    dict(reversal_of_id=17, original_count=2),
    dict(reversal_of_id=17, original_count=4, matched_line=23),
])
def test_partial_or_unpaired_reversal_cannot_change_report(overrides):
    with pytest.raises(ManagementLedgerError):
        _collect(_pair(2, "10.00", **overrides))


@pytest.mark.parametrize("unverified", list(_SCOPED))
def test_foreign_source_id_rejected_without_leaking_identifier(unverified):
    with pytest.raises(ManagementLedgerError) as err:
        _collect(_pair(2, "10.00", **{unverified: 652432}))
    assert "652432" not in str(err.value)


def test_company_filter_and_source_ownership_cover_every_legacy_reference():
    composite = {col.name for fk in JournalEntry.__table__.foreign_key_constraints
                 if "company_id" in fk.columns and len(fk.columns) > 1 for col in fk.columns}
    foreign = {col.name for col in JournalEntry.__table__.columns if col.name.endswith("_id")}
    assert foreign - composite == set(_SCOPED) | {"reversal_of_id"}
    sql = str(_statement(1, _DAY, _DAY).compile(dialect=postgresql.dialect()))
    assert "journal_entries.company_id =" in sql and "journal_entries.year_end_closing_id IS NULL" in sql
    assert all(f"{m.__tablename__}.company_id = journal_entries.company_id" in sql for m in _SCOPED.values())
    assert not any(name in sql for name in ("created_by", "description", "reversed_by", "password_hash"))

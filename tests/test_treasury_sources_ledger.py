"""Monetary and reconciliation rules, no database or banking service."""
from collections import defaultdict
from datetime import date
from decimal import Decimal as D
from types import SimpleNamespace as Record

import pytest

from app.services.management_analysis import ManagementError
from app.services.treasury_sources import (
    _control, _live_event, _money, _resource_errors, _target, read_position,
)


DAY = date(2026, 3, 21)
NEXT = date(2026, 3, 22)
KEY = ("payment_id", 31)


def row(**overrides):
    return Record(**dict(dict(id=1, bank_account_id=9, statement_id=2, transaction_date=DAY, value_date=None,
        amount=D("-10.01"), period_start=None, period_end=None, currency_code="UAH"), **overrides))


def event(key=KEY, **overrides):
    record = dict(id=14, reconciliation_id=14, bank_statement_line_id=1, currency_code="UAH", payment_id=None,
        payroll_disbursement_id=None, payroll_advance_id=None, payroll_bank_batch_id=None,
        matched_amount=D("10.01"), reversal_of_id=None)
    record[key[0]] = key[1]
    return Record(**{**record, **overrides})


def control(*rows, matches=(), keys=None, payments=None, journals=None, recipients=None):
    if keys is None:
        keys = {KEY: (9, DAY, D("-10.01"))}
    if payments is None:
        payments = {k: [(*v, 123)] for k, v in keys.items()}
    return _control(rows or [row()], {e.bank_statement_line_id: [e] for e in matches},
        {e.bank_statement_line_id: e for e in matches}, recipients or {}, keys,
        defaultdict(list, payments), journals or {})


def test_live_projection_requires_active_and_original_event():
    first = event()
    assert _live_event([first], first) == (first, True)
    reversal = event(id=15, reversal_of_id=14)
    assert _live_event([first, reversal], None) == (None, True)
    assert _live_event([first, reversal], first) == (None, False)
    assert _live_event([first], None) == (None, False)
    assert _live_event([], first) == (None, False)
    assert _live_event([first, event(id=18)], first) == (None, False)


@pytest.mark.parametrize("changes", [dict(payment_id=None), dict(payment_id=8),
    dict(payroll_disbursement_id=1), dict(reconciliation_id=9)])
def test_bad_active_link(changes):
    assert _live_event([event()], event(**changes)) == (None, False)


@pytest.mark.parametrize("changes", [dict(payment_id=7), dict(currency_code="EUR"),
    dict(matched_amount=D("10")), dict(reversal_of_id=17)])
def test_bad_reversal(changes):
    patch = dict(dict(reversal_of_id=14, id=15), **changes)
    assert _live_event([event(), event(**patch)], None) == (None, False)


@pytest.mark.parametrize("leg", [[], [(7, DAY, D("-10.01"), 55)], [(9, NEXT, D("-10.01"), 77)],
    [(9, DAY, D("10.01"), 66)], [(9, DAY, D("-10.00"), 66)], [(9, DAY, D("-10.01"), 66)] * 2])
def test_exact_unposted_or_conflicting_payment_never_suggested(leg):
    ledger = {KEY: leg}
    state = control(payments=ledger)
    assert state["lines"][0]["status"] == "unmatched" and not state["lines"][0]["candidate_ids"]
    assert not state["unmatched_payments"][0]["posted"]
    linked = control(matches=[event()], payments=ledger)
    assert linked["lines"][0]["status"] == "conflict"
    assert linked["lines"][0]["unmatched_amount"] == "-10.01"


def test_unique_and_ambiguous_candidates_do_not_settle():
    single = control()
    assert single["lines"][0]["status"] == "candidate" and single["lines"][0]["candidate_ids"] == [31]
    assert single["lines"][0]["unmatched_amount"] == "-10.01" and single["matched_count"] == 0
    two = control(row(), row(id=2))
    assert {r["status"] for r in two["lines"]} == {"ambiguous"}
    several = control(keys={KEY: (9, DAY, D("-10.01")), ("payment_id", 21): (9, DAY, D("-10.01"))})
    assert several["lines"][0]["status"] == "ambiguous"
    assert several["lines"][0]["candidate_ids"] == [21, 31]
    assert several["unresolved_count"] == 1 and len(several["unmatched_payments"]) == 2


def test_date_direction_and_value_date_control():
    assert control(row(transaction_date=NEXT, value_date=DAY))["lines"][0]["candidate_ids"] == [31]
    assert control(row(transaction_date=NEXT))["lines"][0]["warnings"]
    assert control(row(amount=D("-10.02")))["lines"][0]["warnings"]
    for entry in [row(transaction_date=NEXT), row(amount=D("10.01")), row(bank_account_id=8)]:
        assert not control(entry)["lines"][0]["candidate_ids"]
    assert control(row(transaction_date=NEXT), matches=[event()])["lines"][0]["warnings"]


@pytest.mark.parametrize("changes", [dict(amount=D("0")), dict(statement_id=None),
    dict(currency_code="USD"), dict(period_start=NEXT), dict(period_end=date(2025, 1, 1))])
def test_unusable_statement(changes):
    bad = control(row(**changes))
    assert bad["lines"][0]["status"] == "conflict"
    assert not bad["lines"][0]["candidate_ids"]


@pytest.mark.parametrize("target", [(9, DAY, D("10.01")), (10, DAY, D("-10.01")), (9, DAY, D("-10.00"))])
def test_matched_event_with_wrong_direction_bank_or_excess(target):
    assert control(keys={KEY: target}, matches=[event()])["lines"][0]["status"] == "conflict"


def test_partial_split_consumes_only_signed_residual():
    first = event(matched_amount=D("6.00"))
    second = event(id=16, reconciliation_id=16, bank_statement_line_id=2, matched_amount=D("4.01"))
    partial = control(matches=[first])
    assert partial["lines"][0]["status"] == "partial"
    assert partial["lines"][0]["unmatched_amount"] == "-4.01"
    assert partial["unmatched_payments"][0]["unmatched_amount"] == "-4.01"
    pair = control(row(amount=D("-6.00")), row(id=2, amount=D("-4.01")), matches=[first, second])
    assert pair["matched_count"] == 2 and not pair["unmatched_payments"]
    double = control(row(), row(id=2), matches=[event(), second])
    assert [r["status"] for r in double["lines"]] == ["conflict", "conflict"]


@pytest.mark.parametrize("key", ["payroll_advance_id", "payroll_disbursement_id", "payroll_bank_batch_id"])
def test_payroll_lines_do_not_suggest_an_ordinary_payment(key):
    source = (key, 1)
    item = event(source)
    assert _target(item) == source
    result = control(matches=[item], keys={KEY: (9, DAY, D("-10.01")), source: (9, DAY, D("-10.01"))})
    assert result["lines"][0]["status"] == "payroll" and result["lines"][0]["unmatched_amount"] == "0.00"
    assert result["lines"][0]["payment_id"] is None and not result["lines"][0]["candidate_ids"]
    assert len(result["unmatched_payments"]) == 1
    assert control(matches=[item])["lines"][0]["status"] == "conflict"


def test_deduction_recipient_reserved_line():
    recipients = {1: Record(amount=D("10.01"), journal_entry_id=23)}
    result = control(recipients=recipients, journals={23: (9, DAY, D("10.01"))})
    assert result["lines"][0]["status"] == "payroll" and not result["lines"][0]["candidate_ids"]
    assert control(recipients=recipients)["lines"][0]["status"] == "conflict"
    assert control(recipients=recipients, matches=[event()])["lines"][0]["status"] == "conflict"


@pytest.mark.parametrize("kind,code,allowed", [
    ("bank", "31", True), ("bank", "311", True), ("bank", "3111", True), ("bank", "313", True),
    ("bank", "312", False), ("bank", "314", False), ("bank", "315", False), ("bank", "316", False),
    ("bank", "301", False), ("cash", "30", True), ("cash", "301", True), ("cash", "302", False),
    ("cash", "311", False), ("cash", None, False)])
def test_account_assignment(kind, code, allowed):
    item = Record(account_code=code, is_postable=True, account_active=True, account_type="asset",
                  normal_balance="debit")
    assert bool(_resource_errors(item, kind, False, False)) != allowed
    assert _resource_errors(item, kind, True, False)
    assert _resource_errors(item, "bank", False, True)
    for flag in ["is_postable", "account_active", "account_type", "normal_balance"]:
        assert _resource_errors(Record(**{**vars(item), flag: None}), kind, False, False)


@pytest.mark.parametrize("amount", ["Infinity", "-Infinity", "NaN", "0.001", "-0.001"])
def test_bad_money(amount):
    with pytest.raises(ManagementError):
        _money(D(amount))


@pytest.mark.asyncio
@pytest.mark.parametrize("cid,day", [(True, DAY), (0, DAY), (-1, DAY), (1, "2026-03-21")])
async def test_invalid_scope_before_read(cid, day):
    with pytest.raises(ManagementError):
        await read_position(None, cid, day)

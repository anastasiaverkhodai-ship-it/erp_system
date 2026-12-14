"""Block 17. Daily money positions and request boundaries without a database."""
from copy import deepcopy
from datetime import date, timedelta

import pytest
from pydantic import ValidationError

from app.schemas.treasury import Decision, Horizon, Match, Request
from app.services.management_analysis import ManagementError
from app.services.treasury_forecast import project, require_funds


START = date(2027, 12, 31)
KEY = "treasury-test-17"


def day(offset):
    return (START + timedelta(days=offset)).isoformat()


def resource(balance="10.00", *, kind="bank", rid=1, **overrides):
    row = dict(kind=kind, id=rid, name=f"{kind}-{rid}", balance=balance, blocked=False, warnings=[])
    return {**row, **overrides}


def position(*resources, lines=()):
    return dict(as_of=day(0), resources=list(resources), warnings=[],
                reconciliation=dict(lines=list(lines), unmatched_payments=[]))


def payment(amount, state="pending", offset=0, *, direction="outgoing", kind="bank", rid=1, number="TS"):
    return dict(number=number, direction=direction, state=state, kind=kind, resource_id=rid,
                date=day(offset), amount=amount)


def test_approved_reserved_now_spent_once_on_due_date_pending_only_forecast():
    source = position(resource())
    payments = [payment("4.19", "approved", 1), payment("0.81"), payment("3", "draft", 2, direction="incoming")]
    before = deepcopy((source, payments))
    view = project(source, payments, Horizon(days=3))
    assert view["total"] == dict(balance="10.00", reserved="4.19", available="5.81", closing="8.00",
                                 minimum="0.00", first_gap=None, shortfall="0.00")
    assert [(r["date"], r["incoming"], r["pending"], r["approved"], r["outgoing"], r["closing"])
            for r in view["calendar"]] == [
        ("2027-12-31", "0.00", "0.81", "0.00", "0.81", "9.19"),
        ("2028-01-01", "0.00", "0.00", "4.19", "4.19", "5.00"),
        ("2028-01-02", "3.00", "0.00", "0.00", "0.00", "8.00"),
    ]
    assert not view["warnings"]
    assert before == (source, payments)


def test_future_postings_reserve_only_outgoing_and_never_serve_as_spendable_incoming():
    payments = [payment("3.98", "scheduled", 1), payment("20.09", "scheduled", 2, direction="incoming"),
                payment("1.02", "approved", 1), payment("2.00", "pending", 1)]
    view = project(position(resource()), payments, Horizon(days=3))
    assert view["total"]["reserved"] == "5.00"
    assert view["resources"][0]["available"] == "5.00"
    assert [(r["incoming"], r["outgoing"], r["closing"]) for r in view["calendar"]] == [
        ("0.00", "0.00", "10.00"), ("0.00", "7.00", "3.00"), ("20.09", "0.00", "23.09"),
    ]
    with pytest.raises(ManagementError):
        require_funds(view, "bank", 1, "5.01", already_reserved=False)


@pytest.mark.parametrize("direction", ["incoming", "outgoing"])
@pytest.mark.parametrize("state", ["confirmed", "cancelled", "rejected", "withdrawn"])
def test_terminal_payments_never_replay_against_ledger(state, direction):
    view = project(position(resource()), [payment("9.00", state, direction=direction)], Horizon(days=1))
    row = view["calendar"][0]
    assert row["incoming"] == row["outgoing"] == view["total"]["reserved"] == "0.00"
    assert row["closing"] == view["total"]["available"] == "10.00"


def test_unsubmitted_outgoing_draft_not_spent_or_reserved():
    view = project(position(resource()), [payment("12", "draft")], Horizon(days=1))
    assert view["total"]["closing"] == view["total"]["available"] == "10.00"
    assert view["total"]["reserved"] == "0.00"


def test_overdue_outflows_roll_to_today_once_and_stale_income_is_excluded():
    payments = [payment("1.01", "approved", -1, number="AP-17"), payment("0.99", "pending", -3, number="PN-17"),
                payment("2", "draft", -5, direction="incoming", number="IN-17")]
    view = project(position(resource()), payments, Horizon(days=2))
    assert [(r["outgoing"], r["incoming"], r["closing"]) for r in view["calendar"]] == [
        ("2.00", "0.00", "8.00"), ("0.00", "0.00", "8.00")]
    assert view["total"]["available"] == "8.99"
    assert all(any(p["number"] in note for note in view["warnings"]) for p in payments)


def test_90_days_includes_start_leap_day_and_last_day_but_retains_later_commitments():
    payments = [payment("0.01", "approved", 89), payment("2", "approved", 90),
                payment("1.01", "scheduled", 90), payment("3", "draft", 90, direction="incoming")]
    view = project(position(resource()), payments, Horizon(days=90))
    assert [r["date"] for r in view["calendar"]] == [day(i) for i in range(90)]
    assert view["calendar"][60]["date"] == "2028-02-29"
    assert view["calendar"][88]["closing"] == "10.00"
    assert view["calendar"][-1]["outgoing"] == "0.01"
    assert view["total"]["closing"] == "9.99"
    assert view["total"]["reserved"] == "3.02"
    assert view["total"]["available"] == "6.98"


def test_threshold_distinguishes_first_shortage_worst_shortage_and_recovery():
    payments = [payment("0.01", offset=1), payment("10", offset=2),
                payment("10.01", "draft", 3, direction="incoming")]
    view = project(position(resource()), payments, Horizon(days=4, minimum="10"))
    assert [r["closing"] for r in view["calendar"]] == ["10.00", "9.99", "-0.01", "10.00"]
    assert [r["gap"] for r in view["calendar"]] == ["0.00", "0.01", "10.01", "0.00"]
    assert view["total"]["first_gap"] == day(1)
    assert view["total"]["shortfall"] == "10.01"
    assert view["calendar"][2]["risks"] and not view["calendar"][3]["risks"]


def test_same_number_bank_and_cash_are_independent_even_with_positive_company_total():
    payments = [payment("10.01"), payment("0.01", "draft", 1, direction="incoming"),
                payment("2.00", "approved", kind="cash")]
    view = project(position(resource(), resource(kind="cash")), payments, Horizon(days=2))
    bank, cash = view["resources"]
    assert (bank["available"], cash["available"]) == ("10.00", "8.00")
    assert view["total"]["first_gap"] is None
    today, tomorrow = view["calendar"]
    assert today["closing"] == "7.99"
    assert len(today["risks"]) == 1
    assert "bank-1" in today["risks"][0] and "0.01" in today["risks"][0]
    assert not tomorrow["risks"] and view["warnings"]


def test_money_preserves_one_kopeck_above_float_precision():
    view = project(position(resource("99999999999999.99")),
                   [payment("99999999999999.98", "approved")], Horizon(days=1))
    assert view["total"]["closing"] == view["resources"][0]["available"] == "0.01"


@pytest.mark.parametrize("status,unmatched,held", [
    ("conflict", "0.00", True), ("conflict", "2.00", True),
    ("partial", "-0.01", True), ("candidate", "-3.10", True), ("unmatched", "-0.01", True),
    ("matched", "0.00", False), ("partial", "0.01", False), ("unmatched", "1.01", False),
])
def test_reconciliation_hold_is_signed_and_account_specific(status, unmatched, held):
    line = dict(bank_account_id=1, status=status, unmatched_amount=unmatched)
    source = position(resource(), resource(kind="cash"), resource(rid=2), lines=[line])
    view = project(source, [], Horizon(days=1))
    primary, cash, other_bank = view["resources"]
    assert primary["blocked"] is held
    assert primary["available"] == (None if held else "10.00")
    assert (cash["available"], other_bank["available"]) == ("10.00", "10.00")
    assert view["total"]["balance"] == "30.00"
    assert view["total"]["closing"] == (None if held else "30.00")
    if held:
        with pytest.raises(ManagementError):
            require_funds(view, "bank", 1, "0.01", already_reserved=False)
    require_funds(view, "cash", 1, "10.00", already_reserved=False)
    require_funds(view, "bank", 2, "10.00", already_reserved=False)


@pytest.mark.parametrize("source,book", [
    (position(), None), (position(resource(None)), None),
    (position(resource(), resource(None, rid=2)), None),
    (position(resource(blocked=True)), "10.00"),
    (position(resource(warnings=["Неповні дані"])), "10.00"),
])
def test_unavailable_source_does_not_invent_complete_totals(source, book):
    view = project(source, [], Horizon(days=1, minimum="1.00"))
    assert view["total"]["balance"] == book
    assert all(view["total"][k] is None for k in ("available", "closing", "shortfall", "first_gap"))
    assert view["calendar"][0]["closing"] is view["calendar"][0]["gap"] is None
    assert view["warnings"]
    with pytest.raises(ManagementError):
        require_funds(view, "bank", 2 if len(source["resources"]) > 1 else 1, "0.01", already_reserved=False)


@pytest.mark.parametrize("state,direction", [("approved", "outgoing"), ("pending", "outgoing"),
                                              ("draft", "incoming"), ("scheduled", "outgoing")])
def test_unavailable_payment_source_leaves_calendar_totals_unknown(state, direction):
    view = project(position(resource()), [payment("1", state, rid=9, direction=direction)], Horizon(days=1))
    assert view["total"]["closing"] is None and view["warnings"]
    with pytest.raises(ManagementError):
        require_funds(view, "bank", 9, "0.01", already_reserved=True)


@pytest.mark.parametrize("balance,reserved", [("-0.01", None), ("0.00", "0.01"), ("5.00", "5.01")])
def test_overdraft_or_insufficient_backing_blocks_both_approval_and_execution(balance, reserved):
    payments = [payment(reserved, "approved")] if reserved else []
    view = project(position(resource(balance)), payments, Horizon(days=1))
    assert view["resources"][0]["blocked"] and view["resources"][0]["warnings"]
    assert view["total"]["available"] is None
    for execution in (False, True):
        with pytest.raises(ManagementError):
            require_funds(view, "bank", 1, "0.01", already_reserved=execution)


def test_covered_reservation_can_execute_without_second_debit_of_available_funds():
    view = project(position(resource()), [payment("10", "approved")], Horizon(days=1))
    assert view["resources"][0]["available"] == view["total"]["closing"] == "0.00"
    require_funds(view, "bank", 1, "10.00", already_reserved=True)
    with pytest.raises(ManagementError):
        require_funds(view, "bank", 1, "0.01", already_reserved=False)
    with pytest.raises(ManagementError):
        require_funds(view, "bank", 1, "10.01", already_reserved=True)


def test_new_approval_uses_only_free_amount_with_no_reliance_on_projected_receipts():
    view = project(position(resource()), [payment("9.99", "approved"),
                   payment("99", "draft", direction="incoming")], Horizon(days=1))
    require_funds(view, "bank", 1, "0.01", already_reserved=False)
    with pytest.raises(ManagementError):
        require_funds(view, "bank", 1, "0.02", already_reserved=False)


@pytest.mark.parametrize("amount", ["-0.01", "0", "0.00", "1.001", "1,23", "NaN", 1.01, None])
def test_reject_invalid_ledger_payment_and_funding_amounts(amount):
    with pytest.raises(ManagementError):
        project(position(resource()), [payment(amount)], Horizon(days=1))
    view = project(position(resource()), [], Horizon(days=1))
    with pytest.raises(ManagementError):
        require_funds(view, "bank", 1, amount, already_reserved=False)


def test_duplicate_resource_cannot_inflate_company_cash():
    with pytest.raises(ManagementError):
        project(position(resource(), resource()), [], Horizon(days=1))


def test_default_horizon_and_explicit_boundaries():
    assert Horizon().model_dump() == {"days": 30, "minimum": "0.00"}
    assert Horizon(days=90, minimum="9999999999999999.99").days == 90
    assert Horizon(days=1, minimum="0").days == 1


@pytest.mark.parametrize("payload", [
    {"days": 0}, {"days": 91}, {"days": True}, {"days": "30"},
    {"minimum": "-0.01"}, {"minimum": 0.1}, {"minimum": "1.001"}, {"minimum": "10000000000000000"},
    {"as_of": day(0)}, {"balance": "99.00"}, {"company_id": 1},
])
def test_horizon_cannot_override_accounting_facts(payload):
    with pytest.raises(ValidationError):
        Horizon(**payload)


def request(**changes):
    data = dict(request_key=KEY, kind="bank", resource_id=1, counterparty_id=2,
                number="  ПЛ   01  ", direction="outgoing", payment_date=day(0),
                amount="0.01", description="  Оплата   послуг ")
    return Request(**{**data, **changes})


@pytest.mark.parametrize("kind,direction", [("cash", "incoming"), ("bank", "outgoing")])
@pytest.mark.parametrize("amount", ["0.01", "0.1", "1", "99999999999999.99"])
def test_request_normalizes_text_and_keeps_exact_money(kind, direction, amount):
    data = request(kind=kind, direction=direction, amount=amount)
    assert (data.number, data.description) == ("ПЛ 01", "Оплата послуг")
    assert data.payment_date == START and data.amount == amount


@pytest.mark.parametrize("amount", [
    "0", "0.0", "0.00", "-0.01", "1.001", "0,30", "1e2", " 2", "01", ".5", "100000000000000", True, 1, 0.01,
])
def test_request_rejects_noncanonical_nonpositive_and_overflow_amounts(amount):
    with pytest.raises(ValidationError):
        request(amount=amount)


@pytest.mark.parametrize("changes", [
    {"resource_id": "1"}, {"resource_id": True}, {"counterparty_id": 0}, {"counterparty_id": 2147483648},
    {"number": " "}, {"number": "1" * 33}, {"description": "abc\nd"}, {"description": "  "},
    {"payment_date": "2027-02-29"}, {"payment_date": "2028-01-01T10:00:00"}, {"direction": "transfer"},
    {"kind": "card"}, {"company_id": 1}, {"approved": True}, {"currency_code": "UAH"},
    {"created_by": 1}, {"request_key": "tiny"}, {"request_key": "invalid value"},
])
def test_request_requires_valid_existing_identifiers_and_server_owned_fields(changes):
    with pytest.raises(ValidationError):
        request(**changes)


@pytest.mark.parametrize("action", ["reject", "withdraw"])
def test_negative_decision_requires_reason_and_never_takes_statement_line(action):
    assert Decision(request_key=KEY, action=action, reason="  Нова  сума ").reason == "Нова сума"
    for extra in ({}, {"reason": "  "}, {"reason": "Помилка", "statement_line_id": 1}):
        with pytest.raises(ValidationError):
            Decision(request_key=KEY, action=action, **extra)


@pytest.mark.parametrize("action", ["submit", "approve", "confirm"])
def test_regular_decision_rejects_injected_statement_line_and_reason(action):
    assert Decision(request_key=KEY, action=action).statement_line_id is None
    for extra in ({"reason": "Помилка"}, {"statement_line_id": 2}, {"actor_id": 2}, {"amount": "5.00"}):
        with pytest.raises(ValidationError):
            Decision(request_key=KEY, action=action, **extra)


def test_confirm_match_requires_exactly_one_statement_row():
    command = dict(request_key=KEY, action="confirm_match")
    assert Decision(**command, statement_line_id=1).statement_line_id == 1
    for extra in ({}, {"statement_line_id": None}, {"statement_line_id": 0}, {"statement_line_id": "1"},
                  {"statement_line_id": True}, {"statement_line_id": 1, "reason": "Помилка"},
                  {"line_id": 1}, {"statement_line_id": 1, "reconciliation_id": 2}):
        with pytest.raises(ValidationError):
            Decision(**command, **extra)


def test_match_can_only_identify_existing_records():
    command = dict(request_key=KEY, line_id=1, payment_id=2)
    assert Match(**command).model_dump() == command
    for extra in ({"line_id": 0}, {"payment_id": True}, {"payment_id": "2"}, {"matched_amount": "0.01"},
                  {"company_id": 1}, {"statement_line_id": 1}):
        with pytest.raises(ValidationError):
            Match(**{**command, **extra})

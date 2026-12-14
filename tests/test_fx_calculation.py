"""Independent integer/rational checks of exchange valuations and posting effects."""
from datetime import date
from decimal import Decimal as D, localcontext
from fractions import Fraction
from types import SimpleNamespace

import pytest
from pydantic import ValidationError

from app.schemas.fx import Operation, Post, Quote
from app.services.exchange_rate_catalog import ExchangeRateNotFoundError
from app.services.fx_calculation import Calculation, Position, money, offset_kind, quote, reverse_result
from app.services.management_analysis import ManagementError


DAY = date(2026, 12, 14)
RATES = {"USD": D("45.2412"), "EUR": D("48.9931")}
CODES = {
    "asset": ("311", "312", "362", "201", "222", "281"),
    "liability": ("632",), "income": ("703", "711", "714"), "expense": ("92", "942", "945")
}
BASE = dict(day=DAY.isoformat(), code="USD", reference="Документ 1", request_key="fx-check:001")
OPERATIONS = {
    "receivable": dict(amount="1.25", account_id=703, counterparty_id=2),
    "payable": dict(amount="2.50", account_id=92, counterparty_id=2),
    "settle": dict(amount="1.00", debt_id=5, bank_id=4),
    "buy": dict(amount="1.00", actual_uah="45.30", bank_id=4, uah_bank_id=1),
    "sell": dict(amount="1.00", actual_uah="45.20", bank_id=4, uah_bank_id=1),
    "revalue": {}, "reverse": dict(event_id=5),
}


@pytest.fixture
def accounts():
    return {int(code): SimpleNamespace(id=int(code), code=code, account_type=role)
            for role, codes in CODES.items() for code in codes}


def item(kind, amount, cost):
    account = {"receivable": 362, "payable": 632, "bank": 312}[kind]
    return Position(kind, account + 1, "USD", account, "№ " + str(account), D(amount), D(cost))


def assert_book(result, expected):
    """Check all GL accounts, even when either side has several matching entries."""
    totals = {}
    for line in result["lines"]:
        dr, cr = D(line["debit"]), D(line["credit"])
        assert min(dr, cr) == 0 < max(dr, cr)
        assert dr.as_tuple().exponent == cr.as_tuple().exponent == -2
        account = line["account"]
        assert str(line["account_id"]) == account
        totals[account] = totals.get(account, 0) + dr - cr
    assert sum(totals.values()) == 0
    assert totals == {k: D(v) for k, v in expected.items()}


def in_minor_units(value):
    ratio = Fraction(value) * 100
    return (2 * ratio.numerator + ratio.denominator) // (2 * ratio.denominator)


@pytest.mark.parametrize("source,target,amount", [
    ("USD", "EUR", "0.85"),   # Rounding the UAH bridge first would produce 0.79 instead of 0.78.
    ("EUR", "USD", "2.11"),   # The same defect in reverse would produce 2.29 instead of 2.28.
    ("UAH", "EUR", "712.05"), ("USD", "UAH", "101.07"), ("UAH", "UAH", "0.01"),
    ("EUR", "USD", "9999999999999999.99"), ("UAH", "USD", "99142100875013.43"),
])
def test_one_final_round_using_exact_fraction(source, target, amount):
    rates = {**RATES, "UAH": D(1)}
    exact = Fraction(amount) * Fraction(rates[source]) / Fraction(rates[target])
    with localcontext() as ctx:
        ctx.prec = 6
        converted = quote(D(amount), source, target, DAY, RATES)
    assert Fraction(converted) * 100 == in_minor_units(exact)


def test_quote_half_cent_and_under_one_cent():
    assert quote(D("0.20"), "UAH", "USD", DAY, {"USD": D(40)}) == "0.01"
    assert quote(D("0.19"), "UAH", "USD", DAY, {"USD": D(40)}) == "0.00"
    assert quote(D("0.01"), "EUR", "UAH", DAY, {"EUR": D("40.50")}) == "0.41"
    assert quote(D("100"), "USD", "UAH", date(2019, 12, 27), {"USD": D("23.292885")}) == "2329.29"


@pytest.mark.parametrize("source,target,rates", [("EUR", "UAH", {}), ("USD", "EUR", {"USD": D("42")})])
def test_no_implicit_rate_for_missing_leg(source, target, rates):
    with pytest.raises(ExchangeRateNotFoundError):
        quote(D("1"), source, target, DAY, rates)


@pytest.mark.parametrize("amount,cost,parts", [
    ("0.03", "1.36", ["0.01", "0.01", "0.01"]),
    ("100", "4455.55", ["12.17", "44.44", "43.39"]),
    ("99999999999999.91", "4532969000000000.17", ["99999999999998.92", "0.98", "0.01"]),
])
def test_proportion_of_remaining_cost_and_exact_last_cent(amount, cost, parts):
    debt = item("receivable", amount, cost)
    released = []
    for part in map(D, parts):
        expected = Fraction(debt.uah) * Fraction(part) / Fraction(debt.amount)
        with localcontext() as ctx:
            ctx.prec = 5
            actual = debt.basis(part)
        assert Fraction(actual) * 100 == in_minor_units(expected)
        released.append(actual)
        debt.amount -= part
        debt.uah -= actual
    assert debt.amount == debt.uah == 0 and sum(released) == D(cost)
    if amount == "0.03":
        assert released == [D("0.45"), D("0.46"), D("0.45")]


@pytest.mark.parametrize("kind,offset,dr,cr", [
    ("receivable", 703, "362", "703"), ("payable", 92, "92", "632"),
    ("payable", 281, "281", "632"), ("payable", 201, "201", "632"),
])
def test_initial_recognition_in_foreign_units_and_uah(accounts, kind, offset, dr, cr):
    cmd = Operation(**BASE, kind=kind, account_id=offset, counterparty_id=1, amount="40.00")
    calc = Calculation(accounts, RATES["USD"])
    value = calc.value(cmd.amount)
    calc.recognize(cmd, "Тест", value)
    result = calc.result(cmd.amount, value)
    assert_book(result, {dr: "1809.65", cr: "-1809.65"})
    movement, = result["moves"]
    assert (movement["amount"], movement["uah"], movement["kind"]) == ("40.00", "1809.65", kind)
    assert movement["counterparty"] == "Тест"
    assert result["realized"] == result["unrealized"] == result["spread"] == "0.00"


@pytest.mark.parametrize("old,expected,gl", [
    ("400", "20.00", {"312": 420, "362": -400, "714": -20}),
    ("420", "0.00", {"312": 420, "362": -420}),
    ("450", "-30.00", {"312": 420, "362": -450, "945": 30}),
])
def test_incoming_payment_changes_bank_and_recognizes_only_debt_difference(accounts, old, expected, gl):
    calc = Calculation(accounts, D("42"))
    debt, bank = item("receivable", 10, old), item("bank", 5, "206.75")
    calc.settle(debt, bank, D("10"), D("420"))
    result = calc.result(D("10"), D("420"))
    assert_book(result, gl)
    assert result["realized"] == expected
    assert result["cash_effect"] == result["unrealized"] == "0.00"
    left, arrived = result["moves"]
    assert D(left["amount"]) == -debt.amount and D(left["uah"]) == -debt.uah
    assert (arrived["amount"], arrived["uah"]) == ("10.00", "420.00")


@pytest.mark.parametrize("debt_cost,bank_cost,realized,cash,gl", [
    ("800", "830", "-15.00", "5.00", {"632": 400, "312": -415, "714": -5, "945": 20}),
    ("880", "850", "15.00", "-5.00", {"632": 440, "312": -425, "714": -20, "945": 5}),
    ("880", "820", "30.00", "10.00", {"632": 440, "312": -410, "714": -30}),
    ("800", "870", "-35.00", "-15.00", {"632": 400, "312": -435, "945": 35}),
    ("800", "800", "0.00", "20.00", {"632": 400, "312": -400, "714": -20, "945": 20}),
])
def test_partial_payment_settles_liability_and_relieves_bank_at_separate_bases(
        accounts, debt_cost, bank_cost, realized, cash, gl):
    calc = Calculation(accounts, D("42"))
    debt, bank = item("payable", 20, debt_cost), item("bank", 20, bank_cost)
    calc.settle(debt, bank, D("10"), D("420"))
    result = calc.result(D("10"), D("420"))
    assert_book(result, gl)
    assert result["realized"] == realized and result["cash_effect"] == cash
    assert result["unrealized"] == result["spread"] == "0.00"
    assert [D(x["uah"]) for x in result["moves"]] == [-debt.uah / 2, -bank.uah / 2]
    assert all(x["amount"] == "-10.00" for x in result["moves"])


@pytest.mark.parametrize("buy,paid,spread,gl", [
    (True, "428.10", "-8.10", {"312": 420, "311": "-428.10", "942": "8.10"}),
    (True, "420", "0.00", {"312": 420, "311": -420}),
    (True, "415.88", "4.12", {"312": 420, "311": "-415.88", "711": "-4.12"}),
    (False, "421.30", "1.30", {"312": -410, "311": "421.30", "714": -10, "711": "-1.30"}),
    (False, "420", "0.00", {"312": -410, "311": 420, "714": -10}),
    (False, "418.80", "-1.20", {"312": -410, "311": "418.80", "714": -10, "942": "1.20"}),
])
def test_currency_trade_spread_distinct_from_exchange_differences(accounts, buy, paid, spread, gl):
    calc = Calculation(accounts, D("42"))
    calc.exchange(item("bank", 20, "820"), accounts[311], D("10"), D("420"), D(paid), buy=buy)
    result = calc.result(D("10"), D("420"))
    assert_book(result, gl)
    assert result["spread"] == spread and result["unrealized"] == "0.00"
    assert result["realized"] == result["cash_effect"] == ("0.00" if buy else "10.00")
    assert result["moves"][0]["uah"] == ("420.00" if buy else "-410.00")


@pytest.mark.parametrize("rate,deltas,net,cash,gl", [
    ("42", ["20.00", "-30.00", "-10.00"], "-20.00", "-10.00",
     {"362": 20, "632": -30, "312": -10, "714": -20, "945": 40}),
    ("40", ["0.00", "10.00", "-20.00"], "-10.00", "-20.00",
     {"632": 10, "312": -20, "714": -10, "945": 20}),
])
def test_balance_date_revalues_open_monetary_items_and_reverses_exactly(accounts, rate, deltas, net, cash, gl):
    calc = Calculation(accounts, D(rate))
    positions = [item("receivable", 10, 400), item("payable", 20, 810), item("bank", 5, 220),
                 item("receivable", 0, 0)]
    total = calc.revalue(positions)
    assert total == -5 * D(rate)
    result = calc.result(D(0), total)
    assert_book(result, gl)
    assert result["realized"] == result["spread"] == "0.00"
    assert result["unrealized"] == net and result["cash_effect"] == cash
    assert [x["delta"] for x in result["breakdown"]] == deltas
    assert all(x["amount"] == "0.00" for x in result["moves"])
    original = dict(result, bank_id=None, uah_bank_id=None, debt_id=None, actual_uah=None, source="NB")
    undo = reverse_result(original)
    assert_book(undo, {code: -value for code, value in gl.items()})
    assert D(undo["unrealized"]) == -D(net) and D(undo["cash_effect"]) == -D(cash)
    for x, y in zip(undo["breakdown"], result["breakdown"], strict=True):
        assert x["before"] == y["after"] and x["after"] == y["before"]
        assert D(x["delta"]) == -D(y["delta"])


def test_no_double_count_when_settling_a_revalued_receivable(accounts):
    debt, bank = item("receivable", 10, 400), item("bank", 0, 0)
    first = Calculation(accounts, D(42))
    first.revalue([debt])
    debt.uah += D(first.moves[0]["uah"])
    second = Calculation(accounts, D(41))
    second.settle(debt, bank, D(10), D(410))
    assert first.unrealized == 20 and second.realized == -10
    assert first.unrealized + second.realized == 410 - 400


@pytest.mark.parametrize("count", ["0", "-1", "4.01"])
def test_negative_empty_or_overdrawn_position_fails(count):
    with pytest.raises(ManagementError):
        item("bank", 4, "141.99").basis(D(count))


def test_invalid_ledger_and_account_roles_fail(accounts):
    calc = Calculation(accounts, D(42))
    with pytest.raises(ManagementError):
        calc.revalue([item("receivable", 0, 0)])
    with pytest.raises(ManagementError):
        calc.pair(accounts[311], accounts[311], D(1))
    with pytest.raises(ManagementError):
        calc.settle(item("payable", 2, 84), item("bank", 1, 42), D(2), D(84))
    for code in (311, 312, 362, 632, 711, 714, 942, 945):
        assert offset_kind(accounts[code]) is None
    with pytest.raises(ManagementError):
        calc.recognize(Operation(**BASE, kind="receivable", **OPERATIONS["payable"]), "Тест", D(105))
    accounts[714].account_type = "expense"
    with pytest.raises(ManagementError):
        calc.special("714")
    del accounts[945]
    with pytest.raises(ManagementError):
        calc.special("945")
    calc.lines.append({"debit": "1.00", "credit": "0.00"})
    with pytest.raises(ManagementError):
        calc.result(D(1), D(42))


def test_posting_precision_and_numeric_limits(accounts):
    assert money(D("-0.00")) == "0.00"
    assert money(D("9999999999999999.99")) == "9999999999999999.99"
    for value in (D("1.234"), D("NaN"), D("Infinity")):
        with pytest.raises(ManagementError):
            money(value)
    calc = Calculation(accounts, D("42.11"))
    for value in (D("0"), D("9999999999999999.99")):
        with pytest.raises(ManagementError):
            calc.value(value)


@pytest.mark.parametrize("kind", OPERATIONS)
def test_strict_operation_fields_and_post_digest(kind):
    fields = dict(BASE, kind=kind, **OPERATIONS[kind])
    valid = Operation(**fields)
    assert valid.day == DAY
    assert Post(**fields, hash="a" * 64).kind == kind
    with pytest.raises(ValidationError):
        Post(**fields)
    for field in OPERATIONS[kind]:
        for invalid in ({k: v for k, v in fields.items() if k != field}, dict(fields, **{field: None})):
            with pytest.raises(ValidationError):
                Operation(**invalid)
    for name in set().union(*OPERATIONS.values()) - fields.keys():
        with pytest.raises(ValidationError):
            Operation(**fields, **{name: None})


@pytest.mark.parametrize("patch", [
    {"rate": "40.00"}, {"lines": []}, {"day": "2026-02-29"}, {"reference": "   "},
    {"reference": "bad\x00key"}, {"reference": "x" * 121}, {"code": "UAH"}, {"code": "usd"},
    {"bank_id": True}, {"bank_id": 0}, {"debt_id": 2147483648}, {"request_key": "tiny"},
    {"amount": 0}, {"amount": "-1.23"}, {"amount": True}, {"amount": 1.2}, {"amount": "1e2"},
    {"amount": "1.001"}, {"amount": "10000000000000000.00"},
])
def test_invalid_settlement_input(patch):
    data = dict(BASE, kind="settle", **OPERATIONS["settle"])
    with pytest.raises(ValidationError):
        Operation(**{**data, **patch})


def test_quote_rejects_spoofed_rate_and_bad_currency():
    fields = dict(day=DAY.isoformat(), amount="1.25", source="USD", target="UAH")
    assert Quote(**fields).amount == D("1.25")
    for patch in ({"rate": "10.00"}, {"target": "XXX"}, {"amount": "0.001"}, {"amount": 1.25}):
        with pytest.raises(ValidationError):
            Quote(**{**fields, **patch})


@pytest.mark.parametrize("code", ["USD", "EUR", "UAH"])
def test_identity_conversion_without_a_network_quotation(code):
    assert quote(D("9999999999999999.99"), code, code, DAY, {}) == "9999999999999999.99"


def test_revalue_at_unchanged_rate_does_not_create_empty_journal(accounts):
    calc = Calculation(accounts, D("42"))
    total = calc.revalue([item("receivable", "10.00", "420.00")])
    result = calc.result(D(0), total)
    assert total == D(420) and not result["lines"]
    assert result["unrealized"] == result["cash_effect"] == "0.00"
    assert result["breakdown"][0]["delta"] == "0.00"

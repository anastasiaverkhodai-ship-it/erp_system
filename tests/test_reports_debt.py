"""Commercial reporting without a database. All monetary inputs here are integer cents."""
from datetime import date, datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from app.schemas.reports import Report
from app.services.management_analysis import ManagementError
from app.services.reports_debt import Book, Position, _adjust, _day


DAY = date(2026, 6, 15)
EARLY = DAY - timedelta(days=120)


def _book(kind="aging", **filters):
    return Book(Report(kind=kind, start=DAY, end=DAY, **filters), {1: "Контрагент", 2: "Інший"})


def _item(amount=12000, due=DAY, side="customer", currency="UAH", party=1, **optional):
    return Position(side, party, currency, EARLY, "Рахунок", "Рахунок №1", amount, due, **optional)


@pytest.mark.parametrize("difference,band", [
    (-1, "Строк не минув"), (0, "Строк не минув"), (1, "1–30"), (30, "1–30"),
    (31, "31–60"), (60, "31–60"), (61, "61–90"), (90, "61–90"), (91, "91+")])
@pytest.mark.parametrize("side", ["customer", "supplier"])
def test_cutoff_days(side, difference, band):
    book = _book()
    book.add(_item(side=side, due=DAY - timedelta(days=difference)))
    result = book.render()
    only, = result["rows"]
    assert only["values"]["band"] == band
    assert only["values"]["days"] == str(max(0, difference))
    metric = result["metrics"][1 if side == "customer" else 3]
    assert metric["value"] == ("120.00" if difference > 0 else "0.00")


def test_standalone_credit_does_not_reduce_aging_or_cross_currency():
    book = _book()
    for p in (_item(due=EARLY), _item(-3000, due=None), _item(5231, due=None, currency="USD"),
              _item(1325, side="supplier", due=DAY)):
        book.add(p)
    result = book.render()
    assert [m["value"] for m in result["metrics"]] == ["120.00", "120.00", "13.25", "0.00"]
    assert [r["values"]["balance"] for r in result["rows"]] == ["120.00", "-30.00", "52.31", "13.25"]
    assert result["rows"][2]["values"]["days"] is None
    assert len(result["warnings"]) == 3


def test_carry_forward_filtered_and_cancelled_document():
    book = _book("statement", side="supplier", counterparty_id=1)
    book.add(_item())
    book.add(_item(side="supplier", party=2))
    book.add(_item(123, side="supplier"))
    only, = book.render()["rows"]
    assert only["values"]["closing"] == only["values"]["opening"] == "1.23"
    book.add(_item(99, side="supplier", cancelled=DAY))
    only, = book.render()["rows"]
    assert only["values"]["opening"] == "2.22" and only["values"]["closing"] == "1.23"


def test_value_change_storno_reconciles_exactly_and_repeated_storno_fails():
    book = _book()
    p = _item()
    book.add(p)
    corrections = {}
    event = SimpleNamespace(id=1, currency_code="UAH", reversal_of_id=None)
    _adjust(book, {8: p}, corrections, event, 8, "sale", DAY, -937, "Коригування", 90)
    assert book.render()["rows"][0]["values"]["balance"] == "110.63"
    undo = SimpleNamespace(id=2, currency_code="UAH", reversal_of_id=1)
    _adjust(book, {8: p}, corrections, undo, 8, "sale", DAY, -937, "Коригування", 90)
    assert book.render()["rows"][0]["values"]["balance"] == "120.00"
    with pytest.raises(ManagementError):
        _adjust(book, {8: p}, corrections, undo, 8, "sale", DAY, -937, "Коригування", 90)


@pytest.mark.parametrize("conflict", [dict(currency="USD"), dict(party=2), dict(side="supplier"), dict(contract=3)])
def test_wrong_matching_metadata(conflict):
    book = _book()
    p, cash = _item(), _item(-1000, **conflict)
    book.add(p)
    book.add(cash)
    with pytest.raises(ManagementError):
        book.change(p, DAY, -1000, "Розподіл", "№3", cash)


def test_partial_payment_no_double_count_and_over_allocation():
    book = _book("statement")
    p, cash = _item(), _item(-9901)
    book.add(p)
    book.add(cash)
    book.change(p, DAY, -9001, "Розподіл", "№3", cash)
    only, = book.render()["rows"]
    assert only["values"]["closing"] == only["values"]["opening"] == "20.99"
    assert only["details"]["Сума розподілу"] == "90.01"
    book.change(p, DAY, -901, "Розподіл", "№4", cash)
    with pytest.raises(ManagementError):
        book.render()


def test_cutoff_is_calendar_utc():
    assert _day(datetime(2026, 6, 16, 1, 0, tzinfo=timezone(timedelta(hours=3)))) == DAY


def test_refund_after_payment_stays_credit_but_excess_return_stops():
    book = _book()
    p, cash = _item(side="supplier"), _item(-12000, side="supplier")
    book.add(p)
    book.add(cash)
    book.change(p, DAY, -12000, "Розподіл", "№3", cash)
    assert not book.render()["rows"]
    book.change(p, DAY, -4999, "Повернення", "№4")
    only, = book.render()["rows"]
    assert only["values"]["balance"] == "-49.99" and only["values"]["band"] == "Переплата"
    assert only["values"]["days"] is None
    book.change(p, DAY, -7002, "Повернення", "№5")
    with pytest.raises(ManagementError):
        book.render()

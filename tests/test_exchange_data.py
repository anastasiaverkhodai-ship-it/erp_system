"""All source records in these tests are synthetic."""
from decimal import Decimal
import json

import pytest

from app.services.exchange_data import FORMAT, PURPOSE, parse
from app.services.management_analysis import ManagementError


def envelope(kind, value, cid=7):
    file = dict(kind=kind, format=FORMAT, data=value)
    if kind in ("payment", "trade"):
        file.update(company_id=cid, purpose=PURPOSE)
    return file


def encode(data):
    return json.dumps(data, ensure_ascii=False).encode()


def privat(number="TEST-001"):
    line = dict(AUT_MY_ACC=number, AUT_CNTR_NAM="Тест", CCY="UAH", FL_REAL="r", PR_PR="r",
                DAT_OD="01.04.2026", DAT_KL="31.03.2026", TRANTYPE="C", ID="1", SUM="12.01")
    return dict(status="SUCCESS", type="transactions", exist_next_page=False,
                transactions=[line, dict(line, ID="2", TRANTYPE="D", SUM="2.01")])


def test_privat_final_credit_debit_dates_and_stable_source_id():
    packet = privat()
    result, origin = parse("bank_statement", encode(packet), 7)
    assert origin and [r.amount for r in result.lines] == [Decimal("12.01"), Decimal("-2.01")]
    assert result.period_start.isoformat() == result.period_end.isoformat() == "2026-04-01"
    packet["transactions"].reverse()
    assert parse("bank_statement", encode(packet), 7)[0].external_id == result.external_id


@pytest.mark.parametrize("changes", [
    {"TRANTYPE": "?"}, {"PR_PR": "t"}, {"PR_PR": "p"}, {"PR_PR": "n"}, {"FL_REAL": "i"},
    {"CCY": "USD"}, {"ID": "1"}, {"ID": " "}, {"DAT_OD": "31.04.2026"}, {"SUM": "-5"},
    {"SUM": 1.01}, {"SUM": "0.001"}, {"SUM": "NaN"}, {"SUM": "0.00"}, {"SUM": "1e10"},
    {"AUT_MY_ACC": "FOREIGN"}, {"DATE_TIME_DAT_OD_TIM_P": "02.04.2026 10:11:12"},
])
def test_one_bad_transaction_rejects_entire_statement(changes):
    packet = privat()
    packet["transactions"][1].update(changes)
    with pytest.raises(ManagementError):
        parse("bank_statement", encode(packet), 7)


@pytest.mark.parametrize("changes", [
    {"status": "ERROR"}, {"type": "balance"}, {"exist_next_page": True}, {"exist_next_page": 0},
    {"next_page_id": "more"}, {"transactions": []}, {"transactions": [None]},
])
def test_unfinished_or_unrelated_response(changes):
    with pytest.raises(ManagementError):
        parse("bank_statement", encode(dict(privat(), **changes)), 7)


@pytest.mark.parametrize("raw", [
    b"{}", b"\xff", b"[]", b'{"x":1,"x":2}', b'{"format":NaN}', b'{"k":"\\ud800"}',
    b'{"x":' + b"[" * 1500 + b"]" * 1500 + b"}", b"", b"x" * 2000001,
])
def test_unsafe_json_rejected(raw):
    with pytest.raises(ManagementError):
        parse("trade", raw, 7)


@pytest.mark.parametrize("changes", [
    {"status": "confirmed"}, {"cash_desk_id": 1}, {"bank_account_id": True}, {"bank_account_id": None},
    {"direction": "incoming"}, {"created_by": 2}, {"payment_date": 0}, {"payment_date": "2026-02-29"},
    {"currency_code": "USD"}, {"amount": 1.25}, {"amount": "1.001"}, {"amount": "0"},
    {"amount": "Infinity"}, {"counterparty_id": "1"}, {"counterparty_id": 2147483648},
])
def test_payment_only_simple_draft_input(changes):
    data = dict(counterparty_id=1, bank_account_id=3, amount="1.25", direction="outgoing",
                number="A", payment_date="2026-01-01", currency_code="UAH")
    assert parse("payment", encode(envelope("payment", data)), 7)[0].amount == Decimal("1.25")
    with pytest.raises(ManagementError):
        parse("payment", encode(envelope("payment", dict(data, **changes))), 7)


@pytest.mark.parametrize("changes", [
    {"quantity": "0"}, {"unit_price": "-10"}, {"discount_percent": "101"}, {"line_number": 2},
    {"warehouse_id": -1}, {"tax_rate_code": "VAT20"}, {"price_type_code": "MASTER"},
    {"quantity": "1.00001"}, {"product_id": False}, {"source_product_price_id": 5},
])
def test_trade_tax_and_price_snapshot_rules(changes):
    line = dict(product_id=2, quantity="1", unit_price="10.0001")
    data = dict(number="D", counterparty_id=3, direction="purchase", kind="order", lines=[line],
                document_date="2026-04-01", currency_code="UAH")
    assert parse("trade", encode(envelope("trade", data)), 7)[0].lines[0].unit_price == Decimal("10.0001")
    with pytest.raises(ManagementError):
        parse("trade", encode(envelope("trade", data)), 8)
    line.update(changes)
    with pytest.raises(ManagementError):
        parse("trade", encode(envelope("trade", data)), 7)


@pytest.mark.parametrize("changes", [
    {"edrpou": "٠١٢٣٤٥٦٧"}, {"edrpou": None}, {"company_id": 2}, {"created_by": 3},
    {"is_active": False}, {"name": " "}, {"credit_limit": "120.111"}, {"name": "A\x00B"},
])
def test_counterparty_only_named_records_with_real_identifier(changes):
    value = {"name": "Тест", "edrpou": "00042042"}
    raw = encode(envelope("counterparty", value))
    assert parse("counterparty", b"\xef\xbb\xbf" + raw, 7)[0].name == "Тест"
    with pytest.raises(ManagementError):
        parse("counterparty", encode(envelope("counterparty", dict(value, **changes))), 7)


def test_privat_identified_account_holder():
    packet = privat()
    for row in packet["transactions"]:
        row["AUT_MY_CRF"] = "00000021"
    assert parse("bank_statement", encode(packet), 7, edrpou="00000021")[1]
    packet["transactions"][0]["AUT_MY_CRF"] = "00000022"
    with pytest.raises(ManagementError):
        parse("bank_statement", encode(packet), 7, edrpou="00000021")


@pytest.mark.parametrize("rate,day", [("UNKNOWN","2026-03-01"), ("VAT14","2021-02-28")])
def test_tax_version_checked_on_document_day(rate, day):
    line = dict(product_id=2, quantity="1", unit_price="10", tax_rate_code=rate,
                tax_recognition_method="first_event", tax_price_mode="exclusive")
    data = dict(number="D", counterparty_id=3, direction="purchase", kind="invoice", lines=[line],
                document_date=day, currency_code="UAH")
    with pytest.raises(ManagementError):
        parse("trade", encode(envelope("trade", data)), 7)
    line["tax_rate_code"] = "VAT20"
    assert parse("trade", encode(envelope("trade", data)), 7)[0].lines[0].tax_rate_code == "VAT20"

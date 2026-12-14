"""Offline regression for the NBU adapter. Never contact an external service here."""
import asyncio
from dataclasses import FrozenInstanceError
from datetime import date, datetime
from decimal import Decimal, localcontext
from email.message import Message
from hashlib import sha256
from http.client import IncompleteRead
import json
from pathlib import Path
import ssl

import pytest

from app.services import fx_rates as api


_FILE = Path(__file__).resolve().parents[1] / "docs/phase18_sources/nbu_sample.json"
_SAMPLES = json.loads(_FILE.read_bytes())["samples"]
_USD = _SAMPLES[-2]["raw"]
_DAY = date(2026, 12, 14)


@pytest.mark.parametrize("index,code,day,units,rate", [
    (0, "USD", "2019-12-27", 100, "23.292885"),
    (1, "USD", "2019-12-28", 1, "23.6862"),
    (2, "EUR", "2019-12-27", 100, "25.808517"),
    (3, "EUR", "2019-12-28", 1, "26.422"),
    (4, "EUR", "2026-09-06", 1, "51.9382"),
    (5, "USD", "2026-12-14", 1, "45.2412"),
    (6, "EUR", "2026-12-14", 1, "48.9931"),
])
def test_original_nbu_responses(index, code, day, units, rate):
    sample = _SAMPLES[index]
    with localcontext() as ctx:
        ctx.prec = 4
        item = api.parse_rate(code, date.fromisoformat(day), sample["raw"])
    assert item.url == sample["source"]
    assert item.raw == sample["raw"]
    assert item.sha256 == sha256(item.raw.encode()).hexdigest() == sample["sha256"]
    assert item.code == sample["code"] == code
    assert item.day.isoformat() == sample["day"] == day
    assert item.units == units and item.rate == Decimal(rate)
    assert item.nominal == item.rate * units
    with pytest.raises(FrozenInstanceError):
        item.rate = Decimal("50")


def test_original_sample_evidence():
    assert sha256(_FILE.read_bytes()).hexdigest() == "dc0de8ac591c3a465b9f72ad98ae13d765c0e3739572a980397d64e83132ee04"


@pytest.mark.parametrize("patch", [
    {"exchangedate": "13.12.2026"}, {"exchangedate": "20261214"}, {"cc": "EUR"}, {"r030": 978},
    {"r030": "840"}, {"cc": "usd"}, {"rate": True}, {"rate": "45.2412"}, {"rate_per_unit": 45.2413},
    {"units": True}, {"units": 1.0}, {"units": 0}, {"units": -1}, {"units": 100, "rate": 4524.12},
    {"rate": 0, "rate_per_unit": 0}, {"rate": -1, "rate_per_unit": -1},
    {"rate": 1.23567, "rate_per_unit": 1.23567}, {"calcdate": "15.12.2026"},
    {"calcdate": "31.11.2026"}, {"calcdate": 123}, {"special": "X"}, {"special": False},
])
def test_reject_inconsistent_payload(patch):
    row = json.loads(_USD)[0]
    with pytest.raises(api.RateError):
        api.parse_rate("USD", _DAY, json.dumps([dict(row, **patch)]))


@pytest.mark.parametrize("field", ["cc", "r030", "exchangedate", "units", "rate", "rate_per_unit"])
def test_missing_required_field(field):
    row = json.loads(_USD)[0]
    del row[field]
    with pytest.raises(api.RateError):
        api.parse_rate("USD", _DAY, json.dumps([row]))


@pytest.mark.parametrize("invalid", [
    "", None, 1, b"bytes", "[]", "null", "{}", "[0]", "[[]]", "{bad-json}",
    _USD.replace("[", "[[") + "]", json.dumps(json.loads(_USD) * 2),
    _USD.replace('"cc":', '"cc":"USD","cc":'), _USD + "junk", _USD + " " * 16384,
    _USD.replace("45.2412", "1e9"), _USD.replace("45.2412", "1e-9999999"),
    _USD.replace("45.2412", "NaN"), _USD.replace("45.2412", "Infinity"),
    _USD.replace("45.2412", "-Infinity"), _USD.replace("45.2412", "0.000000001"),
    _USD.replace("45.2412", "1" * 28), _USD.replace("45.2412", "1.0" + "0" * 23),
], ids=lambda x: str(x)[:35])
def test_reject_invalid_json_and_numbers(invalid):
    with pytest.raises(api.RateError):
        api.parse_rate("USD", _DAY, invalid)


@pytest.mark.parametrize("extra", [
    {"special": "Y"}, {"special": None}, {"calcdate": " "}, {"another_metadata_key": "ignored"},
    {"rate": 40, "rate_per_unit": 40},
])
def test_supported_metadata_and_integer_quotations(extra):
    row = dict(json.loads(_USD)[0], **extra)
    rate = api.parse_rate("USD", _DAY, json.dumps([row]))
    assert rate.rate == Decimal(str(row["rate"]))


def test_legacy_record_without_optional_keys():
    row = json.loads(_SAMPLES[0]["raw"])[0]
    del row["calcdate"], row["special"]
    rate = api.parse_rate("USD", date(2019, 12, 27), json.dumps([row]))
    assert rate.nominal == Decimal("2329.2885") and rate.rate == Decimal("23.292885")


@pytest.mark.asyncio
@pytest.mark.parametrize("code,day", [
    ("UAH", _DAY), ("GBP", _DAY), ("usd", _DAY), ("", _DAY), (" USD", _DAY),
    ("USD&end=19991231", _DAY), ("EUR\n", _DAY), ([], _DAY), (None, _DAY),
    ("USD", datetime(2026, 12, 14)), ("EUR", "20261214"), ("USD", date(1996, 9, 1)),
    ("EUR", date(1998, 12, 31)),
])
async def test_bad_request_makes_no_connection(monkeypatch, code, day):
    monkeypatch.setattr(api, "_download", lambda *_: pytest.fail("unexpected network call"))
    with pytest.raises(api.RateError):
        await api.fetch_rate(code, day)


class Reply:
    def __init__(self):
        self.body = _USD.encode()
        self.status = 200
        self.headers = Message()
        self.headers["Content-Type"] = "application/json; charset=utf-8"

    def getheader(self, name):
        return self.headers.get(name)

    def read(self, size):
        assert size == 16_385
        return self.body[:size]

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        pass


@pytest.fixture
def connection(monkeypatch):
    reply = Reply()
    log = []

    class FixedOrigin:
        def __init__(self, host, timeout, context):
            assert host == "bank.gov.ua" and 0 < timeout <= 5
            assert context.check_hostname and context.verify_mode == ssl.CERT_REQUIRED
            log.append("connect")

        def request(self, method, path, headers):
            assert method == "GET" and headers == {"Accept": "application/json"}
            assert path == ("/NBU_Exchange/exchange_site?start=20261214&end=20261214"
                            "&valcode=usd&sort=exchangedate&order=desc&json")
            log.append("request")

        def getresponse(self):
            return reply

        def close(self):
            log.append("close")

    monkeypatch.setattr(api, "HTTPSConnection", FixedOrigin)
    yield reply
    assert log == ["connect", "request", "close"]


@pytest.mark.asyncio
async def test_single_verified_origin_and_preserved_bytes(connection):
    connection.headers["Content-Length"] = str(len(connection.body))
    value = await api.fetch_rate("USD", _DAY)
    assert value.raw == _USD and value.sha256 == _SAMPLES[-2]["sha256"]


@pytest.mark.asyncio
@pytest.mark.parametrize("status", [204, 301, 302, 307, 400, 404, 429, 500, 503])
async def test_refuse_http_error_or_redirect(connection, status):
    connection.status = status
    connection.headers["Location"] = "https://example.invalid"
    with pytest.raises(api.RateError):
        await api.fetch_rate("USD", _DAY)


@pytest.mark.asyncio
@pytest.mark.parametrize("field,value", [
    ("Content-Length", "16400"), ("Content-Length", "5"), ("Content-Length", "x"),
    ("Content-Type", "text/html"), ("Content-Encoding", "gzip"),
])
async def test_refuse_wrong_response_headers(connection, field, value):
    del connection.headers[field]
    connection.headers[field] = value
    with pytest.raises(api.RateError):
        await api.fetch_rate("USD", _DAY)


@pytest.mark.asyncio
@pytest.mark.parametrize("bad", [b"\xff", b" " * 20_000, b"<html>error</html>", b"[]"])
async def test_reject_broken_bodies_without_length(connection, bad):
    connection.body = bad
    with pytest.raises(api.RateError):
        await api.fetch_rate("USD", _DAY)


@pytest.mark.asyncio
@pytest.mark.parametrize("problem", [TimeoutError(), ConnectionError(), ssl.SSLError(), IncompleteRead(b"")])
async def test_no_fallback_on_transport_failure(monkeypatch, problem):
    def fail(url):
        raise problem

    monkeypatch.setattr(api, "_download", fail)
    with pytest.raises(api.RateError, match="Не вдалося отримати курс НБУ"):
        await api.fetch_rate("USD", _DAY)


@pytest.mark.asyncio
async def test_cancelled_query_stays_cancelled(monkeypatch):
    def cancelled(_):
        raise asyncio.CancelledError

    monkeypatch.setattr(api, "_download", cancelled)
    with pytest.raises(asyncio.CancelledError):
        await api.fetch_rate("USD", _DAY)

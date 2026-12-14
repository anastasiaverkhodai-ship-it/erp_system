"""One exact-date NBU quotation per call, with the original UTF-8 response."""
import asyncio
from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal, localcontext
from hashlib import sha256
from http.client import HTTPException, HTTPSConnection
import json
import ssl

from app.services.currency_catalog import SYSTEM_CURRENCIES


_HOST = "bank.gov.ua"
_ORIGIN = f"https://{_HOST}"
_CODES = {v.code: int(v.numeric_code) for v in SYSTEM_CURRENCIES if v.code in ("USD", "EUR")}
_MAX_BYTES = 16_384
_INVALID = "Перевірте дату, валюту, номінал та дані відповіді НБУ."
_MISSING = "Немає офіційного курсу НБУ для цієї валюти на вибрану дату."
_UNAVAILABLE = "Не вдалося отримати курс НБУ. Спробуйте пізніше."


class RateError(ValueError):
    """No verified value. Never silently substitute an earlier day's quotation."""


@dataclass(frozen=True, slots=True)
class NbuRate:
    code: str
    day: date
    rate: Decimal
    units: int
    nominal: Decimal
    url: str
    sha256: str
    raw: str


def rate_url(code: str, day: date) -> str:
    if type(code) is not str or code not in _CODES or type(day) is not date:
        raise RateError(_INVALID)
    if day < date(1996, 9, 2) or (code == "EUR" and day < date(1999, 1, 1)):
        raise RateError(_MISSING)
    stamp = day.isoformat().replace("-", "")
    return (f"{_ORIGIN}/NBU_Exchange/exchange_site?start={stamp}&end={stamp}"
            f"&valcode={code.lower()}&sort=exchangedate&order=desc&json")


def _unique(pairs):
    result = dict(pairs)
    if len(result) != len(pairs):
        raise RateError(_INVALID)
    return result


def _decimal(token):
    # The NBU quotes regular decimal numbers. Reject NaN, infinities and
    # exponents before any arithmetic or expansion into fixed point.
    if len(token) > 24 or "e" in token.lower() or not token[-1].isdigit():
        raise RateError(_INVALID)
    return Decimal(token)


def _amount(value, scale):
    if type(value) not in (int, Decimal):
        raise RateError(_INVALID)
    amount = Decimal(value)
    if amount <= 0 or amount.adjusted() > 7 or amount.as_tuple().exponent < -scale:
        raise RateError(_INVALID)
    return amount


def parse_rate(code: str, day: date, raw: str) -> NbuRate:
    """Check the official day, both currency identifiers and both published amounts."""
    url = rate_url(code, day)
    if type(raw) is not str or not 0 < len(raw) <= _MAX_BYTES:
        raise RateError(_INVALID)
    try:
        body = raw.encode("utf-8")
        if len(body) > _MAX_BYTES:
            raise RateError(_INVALID)
        data = json.loads(raw, object_pairs_hook=_unique, parse_float=_decimal, parse_constant=_decimal)
        if data == []:
            raise RateError(_MISSING)
        if type(data) is not list or len(data) != 1 or type(data[0]) is not dict:
            raise RateError(_INVALID)
        row = data[0]
        if (row["exchangedate"] != day.strftime("%d.%m.%Y") or row["cc"] != code
                or type(row["r030"]) is not int or row["r030"] != _CODES[code]):
            raise RateError(_INVALID)
        # Older records may have a blank calculation date. It never sets
        # the effective date, including during weekends and bank holidays.
        calculated = row.get("calcdate")
        if calculated not in (None, "", " "):
            if type(calculated) is not str or datetime.strptime(calculated, "%d.%m.%Y").date() > day:
                raise RateError(_INVALID)
        if row.get("special") is not None and (code != "USD" or row["special"] not in ("Y", "N")):
            raise RateError(_INVALID)
        units = row["units"]
        if type(units) is not int or units != (100 if day < date(2019, 12, 28) else 1):
            raise RateError(_INVALID)
        nominal = _amount(row["rate"], 4)
        rate = _amount(row["rate_per_unit"], 8)
        with localcontext() as ctx:
            ctx.prec = 28
            if rate * units != nominal:
                raise RateError(_INVALID)
    except RateError:
        raise
    except (ValueError, KeyError, ArithmeticError, RecursionError):
        raise RateError(_INVALID) from None
    return NbuRate(code, day, rate, units, nominal, url, sha256(body).hexdigest(), raw)


def _download(url: str) -> str:
    # Direct connection to one trusted origin. No redirects, caller-supplied
    # hosts, credentials, proxy environment or company data in the request.
    conn = HTTPSConnection(_HOST, timeout=5, context=ssl.create_default_context())
    try:
        conn.request("GET", url.removeprefix(_ORIGIN), headers={"Accept": "application/json"})
        with conn.getresponse() as response:
            if response.status != 200:
                raise RateError(_UNAVAILABLE)
            if (response.headers.get_content_type() != "application/json"
                    or response.headers.get("Content-Encoding", "identity").lower() != "identity"):
                raise RateError(_INVALID)
            length = response.getheader("Content-Length")
            if length is not None and (not length.isdecimal() or len(length) > 5 or int(length) > _MAX_BYTES):
                raise RateError(_INVALID)
            body = response.read(_MAX_BYTES + 1)
            if len(body) > _MAX_BYTES or (length is not None and int(length) != len(body)):
                raise RateError(_INVALID)
            return body.decode("utf-8")
    finally:
        conn.close()


async def fetch_rate(code: str, day: date) -> NbuRate:
    """Fetch a single official NBU rate without blocking the application event loop."""
    url = rate_url(code, day)
    try:
        raw = await asyncio.wait_for(asyncio.to_thread(_download, url), timeout=8)
    except (OSError, HTTPException, UnicodeError):
        raise RateError(_UNAVAILABLE) from None
    return parse_rate(code, day, raw)

"""Local interchange only. No signing keys, automatic accounting or official submission."""
import base64
import binascii
from datetime import date, datetime
from decimal import Decimal
from hashlib import sha256
from io import BytesIO
import json
from pathlib import Path
import re
import subprocess
from tempfile import TemporaryDirectory
from xml.etree import ElementTree as ET
from zipfile import BadZipFile, ZipFile, ZIP_DEFLATED, ZIP_STORED
import zlib

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
from sqlalchemy import select

from app.models.counterparty import Counterparty
from app.models.product import Product
from app.models.trade_document import TradeDocument
from app.services import exchange_data, profit_tax_xml as tax
from app.services.management_analysis import ManagementError
from app.schemas.exchange import Receipt

MAX_SIZE = 640 * 1024


def valid(test, message="Перевірте файл, формат, реквізити й отримувача."):
    if not test:
        raise ManagementError(message)


def digest(content):
    return sha256(content).hexdigest()


def canonical(obj):
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False).encode()


def decode(value, length=None):
    try:
        raw = base64.b64decode(value, validate=True)
        valid(0 < len(raw) <= MAX_SIZE and base64.b64encode(raw).decode() == value)
        valid(length is None or len(raw) == length)
        return raw
    except (ValueError, TypeError, binascii.Error):
        raise ManagementError("Перевірте кодування та розмір файла.") from None


def load(raw):
    try:
        data = json.loads(raw.decode("utf-8"), object_pairs_hook=exchange_data._pairs,
                          parse_constant=exchange_data._reject, parse_float=exchange_data._reject)
        exchange_data._check(data)
        valid(isinstance(data, dict))
        return data
    except (ValueError, UnicodeError, RecursionError, TypeError):
        raise ManagementError("Перевірте структуру файлу JSON.") from None


def challenge(file):
    return canonical(dict(format="erp.signature.v1", company_id=file.company_id, file_id=file.id,
                          kind=file.kind, flow=file.flow, size=file.size, sha256=file.sha256))


def verify(public, signature, message):
    try:
        valid(len(public) == 32 and any(public) and public != b"\x01"+bytes(31))
        Ed25519PublicKey.from_public_bytes(public).verify(signature, message)
    except (ValueError, TypeError, InvalidSignature):
        raise ManagementError("Підпис не відповідає файлу або довіреному ключу.") from None


def receipt_message(file, receipt):
    return canonical(dict(source=json.loads(challenge(file)), **receipt.model_dump(exclude={"signature"})))


def read_receipt(file, content, keys):
    data = Receipt.model_validate(load(content))
    valid(data.key_id in keys, "Ключ відправника недоступний.")
    verify(keys[data.key_id]["public"], decode(data.signature, 64), receipt_message(file, data))
    return data


def _text(x, length):
    return type(x) is str and 0 < len(x) <= length and x.strip() == x and x.isprintable()


def validate_edi(raw, *, sender=None, recipient=None):
    x = load(raw)
    valid(set(x) == {"format","sender","recipient","number","day","type","direction","currency","lines"})
    valid(x["format"] == "erp.edi.v1" and x["sender"] != x["recipient"])
    valid(all(type(x[k]) is str and re.fullmatch(r"[0-9]{8}", x[k]) for k in ("sender", "recipient")))
    valid(x["sender"] == sender if sender else x["recipient"] == recipient)
    valid(_text(x["number"], 100) and x["type"] in ("invoice","order")
          and x["direction"] in ("purchase","sale") and x["currency"] == "UAH")
    valid(_text(x["day"], 10) and date.fromisoformat(x["day"]).isoformat() == x["day"])
    valid(isinstance(x["lines"], list) and 1 <= len(x["lines"]) <= 500)
    for line in x["lines"]:
        valid(isinstance(line, dict) and set(line) == {"name","sku","quantity","unit_price","vat","price_mode"})
        valid(_text(line["name"], 255) and _text(line["sku"], 120))
        for field in ("quantity","unit_price"):
            val = line[field]
            valid(type(val) is str and re.fullmatch(r"(?:0|[1-9][0-9]{0,15})(?:[.][0-9]{1,6})?", val))
        valid(Decimal(line["quantity"]) > 0)
        valid((line["vat"] is None and line["price_mode"] is None) or (
            line["vat"] in ("VAT20", "VAT7", "VAT14", "VAT0", "VAT_EXEMPT", "VAT_OUT_OF_SCOPE")
            and line["price_mode"] in ("inclusive","exclusive")))
    return x


async def export_edi(db, access, key):
    company = access.company
    doc = await db.scalar(select(TradeDocument).where(TradeDocument.company_id == company.id, TradeDocument.id == key))
    valid(doc and doc.status in ("confirmed","partially_fulfilled","fulfilled"),
          "Для обміну виберіть підтверджений торговий документ.")
    other = await db.scalar(select(Counterparty.edrpou).where(
        Counterparty.company_id == company.id, Counterparty.id == doc.counterparty_id, Counterparty.is_active))
    valid(company.edrpou and other, "Потрібні коди ЄДРПОУ обох сторін.")
    rows = json.loads(await exchange_data.export_file(db, access, "trade", key))["data"]["lines"]
    goods = {p.id:p for p in await db.scalars(select(Product).where(
        Product.company_id == company.id, Product.id.in_([r["product_id"] for r in rows])))}
    lines = []
    for row in rows:
        item = goods.get(row["product_id"])
        valid(item)
        lines.append(dict(name=item.name, sku=item.sku, quantity=row["quantity"], unit_price=row["unit_price"],
                          vat=row.get("tax_rate_code"), price_mode=row.get("tax_price_mode")))
    data = canonical(dict(format="erp.edi.v1", sender=company.edrpou, recipient=other, number=doc.number,
        day=doc.document_date.isoformat(), type=doc.kind, direction=doc.direction, currency=doc.currency_code, lines=lines))
    validate_edi(data, sender=company.edrpou)
    return data


def _xml(raw):
    prefix = b'<?xml version="1.0" encoding="windows-1251"?>'
    valid(raw.startswith(prefix) and b"<!" not in raw and b"<?" not in raw[len(prefix):] and b"\0" not in raw)
    return ET.fromstring(raw[len(prefix):].decode("cp1251"))


def tax_package(raw, edrpou):
    """Validate the narrow unsigned 2026 profile. Never extract paths from ZIP."""
    try:
        valid(edrpou and re.fullmatch("[0-9]{8}", edrpou) and raw.startswith(b"PK\x03\x04"))
        with ZipFile(BytesIO(raw)) as archive, TemporaryDirectory() as work:
            members = archive.infolist()
            valid(1 <= len(members) <= 3 and not archive.comment)
            docs, shared = {}, None
            for member in members:
                name = member.filename
                valid(member.orig_filename == name and member.compress_type in (ZIP_DEFLATED, ZIP_STORED)
                      and not member.flag_bits & 1 and 0 < member.file_size <= MAX_SIZE)
                valid(re.fullmatch(r"[0-9]{14}J01[0-9]{5}[0-9]{21}\.xml", name))
                with archive.open(member) as f:
                    xml = f.read(MAX_SIZE+1)
                valid(len(xml) == member.file_size)
                root = _xml(xml)
                valid(root.tag == "DECLAR")
                h = root.find("DECLARHEAD")
                valid(h is not None and h.findtext("TIN") == edrpou and root.findtext("DECLARBODY/HTIN") == edrpou)
                code = name[14:22]
                valid(code[3:6] in tax._FORMS.values() and code not in docs)
                valid(root.attrib == {"{http://www.w3.org/2001/XMLSchema-instance}noNamespaceSchemaLocation": code+".xsd"})
                year, month = int(h.findtext("PERIOD_YEAR")), int(h.findtext("PERIOD_MONTH"))
                valid(year == 2026 and month in tax._PERIOD)
                when = datetime.strptime(h.findtext("D_FILL"), "%d%m%Y").date()
                valid(code[-2:] == ("29" if when < date(2026, 10, 1) else "30"))
                end = date(2026, month, 31 if month in (3,12) else 30)
                period, _, deadline = tax._PERIOD[month]
                valid(end < when <= min(tax._today(), tax._PERIOD[12][2]))
                authority = f'{int(h.findtext("C_STI_ORIG")):04d}'
                status = h.findtext("C_DOC_STAN")
                valid(status in ("1","2","3") and (status != "2" or when <= deadline) and (status != "3" or when > deadline))
                markers = {key for _,key,_ in tax._PERIOD.values()
                           if root.findtext("DECLARBODY/"+key) == "1"}
                valid(markers == {tax._PERIOD[month][1]} and root.findtext("DECLARBODY/HZY") == str(year))
                states = {v[0] for v in tax._STATUS.values() if root.findtext("DECLARBODY/"+v[1]) == "1"}
                valid(states == {status})
                number, seq = int(h.findtext("C_DOC_CNT")), int(h.findtext("C_DOC_TYPE"))
                valid(h.findtext("C_DOC") + h.findtext("C_DOC_SUB") + h.findtext("C_DOC_VER") == code)
                valid(h.findtext("PERIOD_TYPE") == period and int(h.findtext("C_REG")) == int(authority[:2])
                      and int(h.findtext("C_RAJ")) == int(authority[2:]))
                valid(name == f"{authority}{edrpou:0>10}{code}{status}{seq:02}{number:07}{period}{month:02}{year}{authority}.xml")
                identity = (year, month, code[-2:], authority, status, seq, number, when)
                valid(shared in (None, identity))
                shared = identity
                docs[code] = (name, h, xml)
            main = "J01001"+shared[2]
            valid(main in docs)
            tax._copy_schemas(Path(work), docs)
            for code, (name,h,xml) in docs.items():
                expected = [n for c,(n,_,_) in docs.items() if c != main] if code == main else [docs[main][0]]
                links = h.findall("LINKED_DOCS/DOC")
                valid(sorted(expected) == sorted(e.findtext("FILENAME") for e in links))
                valid([link.get("NUM") for link in links] == [str(i+1) for i in range(len(links))])
                for link in links:
                    valid(link.get("TYPE") == ("1" if code == main else "2"))
                    target = link.findtext("FILENAME")[14:22]
                    for field in ("C_DOC","C_DOC_SUB","C_DOC_VER","C_DOC_STAN","C_DOC_CNT","C_DOC_TYPE"):
                        valid(link.findtext(field) == docs[target][1].findtext(field))
                tax._validate(Path(work)/(code+".xsd"), xml)
            return sorted(x[0] for x in docs.values())
    except (ValueError, KeyError, TypeError, OSError, RuntimeError, BadZipFile, EOFError, ET.ParseError,
            OverflowError, zlib.error, subprocess.SubprocessError):
        raise ManagementError("Перевірте ZIP з Блоку 14, ЄДРПОУ, період, зв’язки форм і схеми ДПС.") from None

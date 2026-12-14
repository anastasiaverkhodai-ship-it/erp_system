"""Explicit UTF-8 transfer formats. Import never confirms, posts, settles or sends."""
import json
import re
from datetime import date, datetime
from decimal import Decimal
from hashlib import sha256

from fastapi import HTTPException
from pydantic import BaseModel, ConfigDict, Field, model_validator
from sqlalchemy import select, text

from app.models.accounting_period import AccountingPeriod
from app.models.bank_account import BankAccount
from app.models.bank_statement import BankStatement
from app.models.bank_statement_line import BankStatementLine
from app.models.counterparty import Counterparty
from app.models.payment import Payment
from app.models.trade_document import TradeDocument
from app.models.trade_document_line import TradeDocumentLine
from app.schemas.counterparty import CounterpartyCreate
from app.schemas.payment import PaymentCreateRequest
from app.schemas.trade_document import TradeDocumentCreate, TradeDocumentLineCreate
from app.services import bank_statement_service as bank
from app.services import payment_lifecycle_service as payments
from app.services.management_analysis import ManagementError
from app.services.tax_rate_catalog import TaxRateCatalogError
from app.services.ukrainian_vat_rate_catalog import UKRAINIAN_VAT_RATE_CATALOG


READ = {
    "bank_statement": ("bank_accounts.read", "payments.read"),
    "payment": ("payments.read", "bank_accounts.read", "counterparties.read"),
    "trade": ("trade_documents.read", "counterparties.read", "products.read"),
    "counterparty": ("counterparties.read",),
}
WRITE = {k: READ[k] + (p,) for k, p in {
    "bank_statement": "payments.manage", "payment": "payments.manage",
    "trade": "trade_documents.create", "counterparty": "counterparties.create",
}.items()}
FORMAT = "erp.exchange.v1"
PURPOSE = "internal_copy_only"
FAIL = "Перевірте формат, підприємство, реквізити й унікальність запису."


def _require(ok):
    if not ok:
        raise ManagementError(FAIL)


def _pairs(pairs):
    result = {}
    for key, value in pairs:
        _require(key not in result)
        result[key] = value
    return result


def _reject(_):
    raise ManagementError("Для сум, кількості та цін використовуйте рядки з десятковою крапкою.")


def _check(node, depth=0):
    _require(depth <= 6)
    if isinstance(node, dict):
        for key, value in node.items():
            _require(key and key.isprintable())
            _check(value, depth + 1)
    elif isinstance(node, list):
        _require(len(node) <= 500)
        for value in node:
            _check(value, depth + 1)
    elif isinstance(node, str):
        _require(not re.search(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f\ud800-\udfff]", node))
    elif type(node) is int:
        _require(0 <= node <= 2147483647)


class _Party(CounterpartyCreate):
    model_config = ConfigDict(extra="forbid")


class _TradeLine(TradeDocumentLineCreate):
    model_config = ConfigDict(extra="forbid")


class _Trade(TradeDocumentCreate):
    model_config = ConfigDict(extra="forbid")
    lines: list[_TradeLine] = Field(min_length=1, max_length=500)


class _Line(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    external_line_id: str = Field(min_length=1, max_length=255)
    transaction_date: date
    value_date: date | None = None
    amount: Decimal = Field(max_digits=18, decimal_places=2, allow_inf_nan=False)
    currency_code: str = Field(pattern=r"^[A-Z]{3}$")
    counterparty_name: str | None = Field(default=None, max_length=500)
    counterparty_account: str | None = Field(default=None, max_length=255)
    payment_reference: str | None = Field(default=None, max_length=1000)
    description: str | None = Field(default=None, max_length=2000)


class _Statement(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    account_number: str = Field(min_length=1, max_length=100)
    external_id: str = Field(min_length=1, max_length=255)
    statement_date: date | None = None
    period_start: date | None = None
    period_end: date | None = None
    lines: list[_Line] = Field(min_length=1, max_length=500)

    @model_validator(mode="after")
    def consistent(self):
        _require(len({line.external_line_id for line in self.lines}) == len(self.lines))
        _require(len({line.currency_code for line in self.lines}) == 1)
        _require((self.period_start is None) == (self.period_end is None))
        for line in self.lines:
            _require(line.amount and (not self.period_start or
                                     self.period_start <= line.transaction_date <= self.period_end))
        return self


def _privat(doc, edrpou):
    # Privat24 for business, Autoclient API 3.0.0, single complete account response.
    _require(set(doc) <= {"status", "type", "exist_next_page", "next_page_id", "transactions"})
    _require(doc.get("status") == "SUCCESS" and doc.get("type") == "transactions"
             and doc.get("exist_next_page") is False and not doc.get("next_page_id"))
    rows = doc.get("transactions")
    _require(isinstance(rows, list) and rows and isinstance(rows[0], dict))
    account = rows[0]["AUT_MY_ACC"]
    lines = []
    for row in rows:
        _require(isinstance(row, dict) and row.get("AUT_MY_ACC") == account
                 and row.get("FL_REAL") == row.get("PR_PR") == "r"
                 and row.get("TRANTYPE") in ("D", "C"))
        if "AUT_MY_CRF" in row:
            _require(edrpou and row["AUT_MY_CRF"] == edrpou)
        day = datetime.strptime(row["DAT_OD"], "%d.%m.%Y").date()
        if row.get("DATE_TIME_DAT_OD_TIM_P"):
            _require(row["DATE_TIME_DAT_OD_TIM_P"].startswith(row["DAT_OD"] + " "))
        _require(isinstance(row["ID"], str) and row["ID"].strip())
        _require(isinstance(row["SUM"], str) and re.fullmatch(r"[0-9]{1,16}(\.[0-9]{1,2})?", row["SUM"]))
        lines.append(dict(external_line_id="privat24:" + row["ID"].strip(),
                          transaction_date=day.isoformat(), value_date=day.isoformat(),
                          amount=("-" if row["TRANTYPE"] == "D" else "") + row["SUM"],
                          currency_code=row["CCY"], counterparty_name=row.get("AUT_CNTR_NAM"),
                          counterparty_account=row.get("AUT_CNTR_ACC"), description=row.get("OSND"),
                          payment_reference=row.get("REF")))
    ids = sorted(row["external_line_id"] for row in lines)
    digest = sha256(json.dumps([account, ids]).encode()).hexdigest()
    dates = [row["transaction_date"] for row in lines]
    return dict(account_number=account, external_id="privat24:" + digest,
                period_start=min(dates), period_end=max(dates), lines=lines)


def _encode(data):
    return json.dumps(data, ensure_ascii=False, sort_keys=True, allow_nan=False,
                      separators=(",", ":"), default=str).encode()


def _decimal(value, places):
    _require(isinstance(value, str) and re.fullmatch(r"-?[0-9]{1,18}(?:\.[0-9]{1," + str(places) + "})?", value))


def parse(kind, raw, cid, *, edrpou=None):
    try:
        _require(kind in READ and 0 < len(raw) <= 640 * 1024)
        payload = json.loads(raw.decode("utf-8-sig"), object_pairs_hook=_pairs,
                             parse_float=_reject, parse_constant=_reject)
        _check(payload)
        _require(isinstance(payload, dict))
        privat = kind == "bank_statement" and "transactions" in payload
        if privat:
            data = _privat(payload, edrpou)
        else:
            required = {"format", "kind", "data"}
            if kind in ("payment", "trade"):
                required |= {"company_id", "purpose"}
                _require(type(payload["company_id"]) is int and payload["company_id"] == cid
                         and payload["purpose"] == PURPOSE)
            _require(set(payload) == required and payload["format"] == FORMAT and payload["kind"] == kind)
            data = payload["data"]
        _require(isinstance(data, dict))
        if kind == "counterparty":
            if "credit_limit" in data:
                _decimal(data["credit_limit"], 2)
            result = _Party.model_validate_json(_encode(data), strict=True)
            _require((result.tax_number or result.edrpou) and result.default_currency_code == "UAH")
            _require(all(not value or value.isascii() for value in
                         (result.tax_number, result.edrpou, result.vat_number)))
        elif kind == "bank_statement":
            for line in data["lines"]:
                _decimal(line["amount"], 2)
            result = _Statement.model_validate_json(_encode(data), strict=True)
        elif kind == "payment":
            _decimal(data["amount"], 2)
            result = PaymentCreateRequest.model_validate_json(_encode(data), strict=True)
            _require(result.direction == "outgoing" and result.bank_account_id and not result.cash_desk_id
                     and result.currency_code == "UAH")
        else:
            for line in data["lines"]:
                _decimal(line["quantity"], 4)
                _decimal(line["unit_price"], 4)
                for k in ("discount_percent", "discount_amount_per_unit"):
                    if line.get(k) is not None:
                        _decimal(line[k], 4)
            result = _Trade.model_validate_json(_encode(data), strict=True)
            _require(result.currency_code == "UAH")
            for line in result.lines:
                if line.tax_rate_code:
                    UKRAINIAN_VAT_RATE_CATALOG.get_effective(line.tax_rate_code, result.document_date)
        return result, privat
    except (ValueError, KeyError, TypeError, RecursionError, AttributeError, ArithmeticError, TaxRateCatalogError):
        raise ManagementError(FAIL) from None


async def _load(db, model, cid, key):
    row = await db.scalar(select(model).where(model.company_id == cid, model.id == key))
    _require(row)
    return row


async def _import_statement(db, cid, actor, key, data, privat):
    # Match the actual selected account. A payload cannot choose an arbitrary ERP account id.
    # A row lock alone leaves a REPEATABLE READ waiter with a stale snapshot.
    # Touch only the id to force a conflicting importer to retry from a new
    # snapshot. Do not trigger the ORM's updated_at default or change business data.
    account = await db.scalar(text("""
        UPDATE bank_accounts SET id=id
         WHERE company_id=:company AND id=:key AND is_active
           AND account_number=:number AND currency_code=:currency RETURNING id
    """), dict(company=cid, key=key, number=data.account_number, currency=data.lines[0].currency_code))
    _require(account == key)
    prior = select(BankStatementLine.id).where(
        BankStatementLine.company_id == cid, BankStatementLine.bank_account_id == key,
        BankStatementLine.external_line_id.in_([r.external_line_id for r in data.lines]))
    if await db.scalar(prior.limit(1)):
        raise ManagementError("Операцію з цим номером вже імпортовано на цей рахунок.")
    header = data.model_dump(exclude={"lines", "account_number"})
    statement = await bank.create_bank_statement(
        db, company_id=cid, bank_account_id=key, created_by=actor, source_reference=None,
        source_type="privat24" if privat else "exchange", **header)
    for line in data.lines:
        await bank.append_bank_statement_line(
            db, company_id=cid, bank_statement_id=statement.id, raw_payload=None, **line.model_dump())
    return statement.id


async def _import_trade(db, cid, actor, data):
    from app.api.v1 import trade_documents as trade

    party = await trade._get_active_counterparty(db, company_id=cid, counterparty_id=data.counterparty_id)
    refs = dict(company_id=cid, counterparty_id=data.counterparty_id, contract_id=data.contract_id,
                direction=data.direction, document_date=data.document_date, currency_code=data.currency_code)
    contract = await trade._validate_contract(db, **refs)
    await trade._validate_lines(db, company_id=cid, lines=data.lines)
    await trade._validate_unique_number(db, company_id=cid, direction=data.direction,
                                        kind=data.kind, number=data.number)
    values = data.model_dump(exclude={"lines"})
    if data.direction == "purchase":
        days = data.payment_term_days if "payment_term_days" in data.model_fields_set else None
        values["payment_term_days"] = trade._purchase_terms(party, contract, days)
    doc = TradeDocument(company_id=cid, status="draft", created_by=actor, **values)
    db.add(doc)
    await db.flush()
    for position, line in enumerate(data.lines, 1):
        price = await trade._resolve_trade_line_price_snapshot(db, line_data=line, **refs)
        tax = line.model_dump(include={"tax_rate_code", "tax_recognition_method", "tax_price_mode",
                                       "tax_legal_basis", "no_vat_reason"})
        db.add(TradeDocumentLine(company_id=cid, trade_document_id=doc.id, line_number=position,
                                 product_id=line.product_id, warehouse_id=line.warehouse_id,
                                 quantity=line.quantity, **price, **tax))
    await db.flush()
    return doc.id


async def import_file(db, access, kind, raw, target_id, request_key):
    """The enclosing exchange transaction owns request replay, commit and rollback."""
    _require(kind in WRITE)
    access.check(*WRITE[kind])
    _require((target_id is not None) == (kind == "bank_statement"))
    cid, actor = access.company.id, access.actor_id
    data, privat = parse(kind, raw, cid, edrpou=access.company.edrpou)
    try:
        if kind == "bank_statement":
            return await _import_statement(db, cid, actor, target_id, data, privat)
        if kind == "counterparty":
            from app.api.v1.counterparties import _validate_unique_identifiers
            values = data.model_dump()
            await _validate_unique_identifiers(db=db, company_id=cid, values=values)
            row = Counterparty(company_id=cid, is_active=True, **values)
            db.add(row)
            await db.flush()
            return row.id
        day = data.payment_date if kind == "payment" else data.document_date
        _require(await db.scalar(select(AccountingPeriod.id).where(
            AccountingPeriod.company_id == cid, AccountingPeriod.start_date <= day,
            AccountingPeriod.end_date >= day, AccountingPeriod.status == "open",
            AccountingPeriod.is_locked.is_(False))))
        if kind == "trade":
            return await _import_trade(db, cid, actor, data)
        row = await payments.create_payment_draft(db, company_id=cid, created_by=actor, **data.model_dump())
        return row.id
    except (payments.PaymentLifecycleError, bank.BankStatementError, HTTPException, ValueError):
        raise ManagementError(FAIL) from None


def _extract(row, fields):
    return {name: getattr(row, name) for name in fields}


async def export_file(db, access, kind, target_id):
    _require(kind in READ)
    access.check(*READ[kind])
    cid = access.company.id
    doc = dict(format=FORMAT, kind=kind)
    if kind == "counterparty":
        party = await _load(db, Counterparty, cid, target_id)
        _require(party.is_active)
        data = _extract(party, CounterpartyCreate.model_fields)
    elif kind == "bank_statement":
        header = await _load(db, BankStatement, cid, target_id)
        account = await _load(db, BankAccount, cid, header.bank_account_id)
        lines = await db.scalars(select(BankStatementLine).where(
            BankStatementLine.company_id == cid, BankStatementLine.bank_statement_id == target_id
        ).order_by(BankStatementLine.id).limit(501))
        data = dict(account_number=account.account_number, external_id=header.external_id,
                    statement_date=header.statement_date, period_start=header.period_start,
                    period_end=header.period_end, lines=[_extract(r, _Line.model_fields) for r in lines])
    elif kind == "payment":
        payment = await _load(db, Payment, cid, target_id)
        _require(payment.status == "confirmed" and payment.confirmed_at and not payment.cancelled_at)
        try:
            await payments.revalidate_payment_references(db, payment=payment)
        except payments.PaymentLifecycleError:
            raise ManagementError(FAIL) from None
        data = _extract(payment, PaymentCreateRequest.model_fields)
    else:
        trade = await _load(db, TradeDocument, cid, target_id)
        _require(trade.status in ("draft", "confirmed", "partially_fulfilled", "fulfilled"))
        data = _extract(trade, set(TradeDocumentCreate.model_fields) - {"lines"})
        fields = set(TradeDocumentLineCreate.model_fields) - {
            "discount_percent", "discount_amount_per_unit", "price_type_code"}
        rows = await db.scalars(select(TradeDocumentLine).where(TradeDocumentLine.company_id == cid,
            TradeDocumentLine.trade_document_id == trade.id).order_by(TradeDocumentLine.line_number).limit(501))
        # Fixed final price only. Never reuse the source company's mutable price policy.
        data["lines"] = [_extract(row, fields) for row in rows]
    if kind in ("payment", "trade"):
        doc.update(company_id=cid, purpose=PURPOSE)
    raw = _encode(dict(doc, data=data))
    parse(kind, raw, cid)
    return raw

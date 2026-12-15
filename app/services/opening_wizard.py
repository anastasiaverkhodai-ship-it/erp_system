"""Checked local cutover. All materialisation goes through the existing opening services."""
import calendar
from collections import defaultdict
from datetime import date
from decimal import Decimal, ROUND_HALF_UP, localcontext
import hmac
import re
from typing import Annotated

from fastapi import HTTPException
from pydantic import BaseModel, ConfigDict, Field, StrictBool, model_validator
from sqlalchemy import or_, select, tuple_
from sqlalchemy.orm import selectinload

from app.core.config import settings
from app.models.account import Account
from app.models.accounting_period import AccountingPeriod
from app.models.cash_desk import CashDesk
from app.models.company import Company
from app.models.contract import Contract
from app.models.counterparty import Counterparty
from app.models.counterparty_open_item import CounterpartyOpenItem
from app.models.document import Document
from app.models.fixed_asset import FixedAsset
from app.models.fixed_asset_commissioning import FixedAssetCommissioning
from app.models.fixed_asset_opening_balance import FixedAssetOpeningBalance
from app.models.stock_lot import StockLot
from app.models.journal_entry import JournalEntry
from app.models.opening_balance import OpeningBalance
from app.models.opening_balance_detail import OpeningBalanceDetail
from app.models.product import Product
from app.models.stock_ledger import StockLedger
from app.models.warehouse import Warehouse
from app.models.year_end_closing import YearEndClosing
from app.schemas.opening_balance import OpeningBalanceCreate, OpeningBalanceLineCreate
from app.schemas.opening_balance_detail import (
    OpeningDebtLine, OpeningDetailsCreate, OpeningFixedAssetLine, OpeningStockLine,
)
from app.services.accounting_account_roles import AccountingAccountRole as Role
from app.services.accounting_account_role_resolver import (
    AccountingAccountRoleResolutionError, resolve_company_account_roles,
)
from app.services.idempotency_fingerprint_service import generate_request_fingerprint
from app.services.opening_balance_detail_service import attach_opening_details
from app.services.opening_balance_service import (
    OpeningBalanceError, create_opening_balance, post_opening_balance,
)
from app.services.year_end_closing_service import ensure_year_not_closed

READ = frozenset(("accounts.read", "reports.read", "journal_entries.read", "accounting.periods.read",
                  "products.read", "warehouse.read", "documents.read", "counterparties.read",
                  "contracts.read", "counterparty_open_items.read"))
POST = frozenset(("journal_entries.create", "journal_entries.post"))
ROLES = {"stock": Role.INVENTORY_GOODS, "receivable": Role.CUSTOMER_RECEIVABLES, "payable": Role.SUPPLIER_PAYABLES}
ZERO = Decimal(0)
CENT = Decimal(".01")
Source = Annotated[Decimal, Field(ge=0, max_digits=21, decimal_places=2)]


class Input(BaseModel):
    model_config = ConfigDict(extra="forbid")
    opening_date: date
    description: str = Field(min_length=1, max_length=500)
    source_debit: Source
    source_credit: Source
    open_period: StrictBool = False
    lines: list[OpeningBalanceLineCreate] = Field(min_length=2, max_length=1000)
    stock: list[OpeningStockLine] = Field(default_factory=list, max_length=1000)
    debts: list[OpeningDebtLine] = Field(default_factory=list, max_length=1000)
    fixed_assets: list[OpeningFixedAssetLine] = Field(default_factory=list, max_length=1000)

    @model_validator(mode="before")
    @classmethod
    def exact_values(cls, raw):
        # Never let a browser float, boolean, exponent or timestamp become money, an ID or a date.
        def visit(item):
            if isinstance(item, list):
                for part in item:
                    visit(part)
            elif isinstance(item, dict):
                for key, value in item.items():
                    if key.endswith("_id") and not (key == "contract_id" and value is None):
                        if type(value) is not int or not 1 <= value <= 2147483647:
                            raise ValueError()
                    if key in {"debit", "credit", "source_debit", "source_credit", "amount", "original_cost",
                               "accumulated_depreciation", "quantity", "unit_cost"}:
                        places = 4 if key in {"quantity", "unit_cost"} else 2
                        if not isinstance(value, str) or not re.fullmatch(r"[0-9]{1,19}(?:\.[0-9]{1,%d})?" % places, value):
                            raise ValueError()
                    if key.endswith("_date") and (not isinstance(value, str)
                                                 or not re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", value)):
                        raise ValueError()
                    if key in {"reference", "description"} and (
                        not isinstance(value, str) or not value.strip() or not value.isprintable()
                    ):
                        raise ValueError()
                    if isinstance(value, (list, dict)):
                        visit(value)
        visit(raw)
        return raw

    @model_validator(mode="after")
    def source(self):
        if any(row.description is not None for row in self.lines):
            raise ValueError()
        self.description = self.description.strip()
        for row in self.debts:
            row.reference = row.reference.strip()
        return self


class Confirmation(Input):
    token: str = Field(pattern=r"^[a-f0-9]{64}$")
    confirm: StrictBool


def money(value):
    return format(value, ".2f")


def value_of(row):
    with localcontext() as ctx:
        ctx.prec = 42
        return (row.quantity * row.unit_cost).quantize(CENT, rounding=ROUND_HALF_UP)


def totals(data):
    sums = {
        "debit": sum((r.debit for r in data.lines), ZERO),
        "credit": sum((r.credit for r in data.lines), ZERO),
        "stock": sum((value_of(r) for r in data.stock), ZERO),
        "original_cost": sum((r.original_cost for r in data.fixed_assets), ZERO),
        "accumulated_depreciation": sum((r.accumulated_depreciation for r in data.fixed_assets), ZERO),
    }
    for kind in ("receivable", "payable"):
        sums[kind] = sum((r.amount for r in data.debts if r.item_type == kind), ZERO)
    sums["difference"] = sums["debit"] - sums["credit"]
    return sums


def identity(company_id, data):
    # The opening already has an immutable idempotency key. Retain both independently entered
    # controls and the canonical digest there, leaving the ledger as the only source of postings.
    def normalize(row):
        return {key: (format(value.normalize(), "f") if isinstance(value, Decimal) else value)
                for key, value in row.model_dump().items()}

    def hashes(items):
        return sorted(generate_request_fingerprint({
            k: v.isoformat() if isinstance(v, date) else v for k, v in normalize(row).items()
        }) for row in items)
    debit, credit = money(data.source_debit), money(data.source_credit)
    digest = generate_request_fingerprint(dict(
        company=company_id, day=data.opening_date.isoformat(), source=data.description,
        debit=debit, credit=credit, lines=hashes(data.lines), stock=hashes(data.stock),
        debts=hashes(data.debts), assets=hashes(data.fixed_assets)))
    return f"ow1:{debit}:{credit}:{digest}"


def ticket(access, data):
    # Bind confirmation to the exact preview, including its order and permission to add a period.
    digest = generate_request_fingerprint(data.model_dump(mode="json", exclude={"confirm", "token"}))
    body = f"opening-v1:{access.company.id}:{access.actor_id}:{digest}"
    return hmac.digest(settings.jwt_secret.encode(), body.encode(), "sha256").hex()


async def _rows(db, model, company_id, *conditions):
    return (await db.scalars(select(model).where(
        model.company_id == company_id, *conditions).order_by(model.id))).all()


async def catalogue(db, access):
    access.check(*READ)
    company_id = access.company.id
    try:
        by_role = await resolve_company_account_roles(db, company_id=company_id, roles=ROLES.values())
    except AccountingAccountRoleResolutionError as exc:
        raise HTTPException(409, "Перевірте робочий план рахунків.") from exc
    roles = {k: by_role[r].id for k, r in ROLES.items()}
    if len(set(roles.values())) != len(roles):
        raise HTTPException(409, "Для товарів, покупців і постачальників потрібні окремі рахунки.")
    accounts = await _rows(db, Account, company_id, Account.is_postable.is_(True), Account.is_active.is_(True))
    cash = set(await db.scalars(select(CashDesk.accounting_account_id).where(CashDesk.company_id == company_id)))
    periods = await _rows(db, AccountingPeriod, company_id)
    assets = await _rows(db, FixedAsset, company_id)
    async def lookup(model, *names, conditions=()):
        return [dict(id=row.id, **{key: getattr(row, key) for key in names})
                for row in await _rows(db, model, company_id, *conditions)]

    return dict(
        accounts=[dict(id=r.id, code=r.code, name=r.name, normal_balance=r.normal_balance.value)
                  for r in sorted(accounts, key=lambda a: a.code)
                  if r.id not in cash and r.account_type != "off_balance"],
        roles=roles,
        products=await lookup(Product, "name", "sku", conditions=(Product.is_active.is_(True),)),
        warehouses=await lookup(Warehouse, "name", conditions=(Warehouse.is_active.is_(True),)),
        counterparties=await lookup(Counterparty, "name", "counterparty_type", conditions=(Counterparty.is_active.is_(True),)),
        contracts=await lookup(Contract, "number", "counterparty_id", "contract_type", "start_date",
                               conditions=(Contract.currency_code == "UAH",)),
        fixed_assets=[dict(id=r.id, name=r.name, inventory_number=r.asset_number, status=r.status.value,
                           asset_account_id=r.asset_account_id, depreciation_account_id=r.accumulated_depreciation_account_id,
                           acquisition_date=r.acquisition_date, original_cost=money(r.original_cost),
                           salvage_value=money(r.salvage_value)) for r in assets],
        periods=[dict(start_date=r.start_date, end_date=r.end_date, open=r.status == "open" and not r.is_locked)
                 for r in periods],
        can_post=POST <= access.rights, can_open_period="accounting.periods.manage" in access.rights,
        blocked_reason=await block(db, company_id),
    )


async def block(db, company_id):
    existing = await db.scalar(select(OpeningBalance.id).join(
        JournalEntry, JournalEntry.id == OpeningBalance.journal_entry_id
    ).where(OpeningBalance.company_id == company_id, JournalEntry.company_id == company_id,
            JournalEntry.status != "reversed").limit(1))
    if existing is not None:
        return "Початкові залишки вже внесено. Перевірте історію та журнал проводок."
    if await db.scalar(select(JournalEntry.id).where(
            JournalEntry.company_id == company_id, JournalEntry.status == "posted",
            JournalEntry.reversal_of_id.is_(None)).limit(1)):
        return "У підприємстві вже є проведення. Звірте журнал до перенесення залишків."
    return None


def check_rows(data, cat, sums):
    errors = []
    ids = {x["id"]: x for x in cat["accounts"]}
    sides = set()
    actual = defaultdict(lambda: [ZERO, ZERO])
    expected = defaultdict(lambda: [ZERO, ZERO])
    if data.opening_date > date.today() or data.opening_date.year < 2000:
        errors.append("Оберіть дату від 01.01.2000 до сьогодні включно.")
    if sums["debit"] != sums["credit"] or not sums["debit"]:
        errors.append("Сума дебету і кредиту має збігатися й бути більшою за нуль.")
    if sums["debit"] != data.source_debit or sums["credit"] != data.source_credit:
        errors.append("Залишки за рахунками не збігаються з контрольними сумами джерела.")
    asset_accounts = {row[name] for row in cat["fixed_assets"]
                      for name in ("asset_account_id", "depreciation_account_id")}
    for line in data.lines:
        if line.account_id not in ids:
            errors.append("Оберіть активний рахунок для проведень свого підприємства без прив’язки до фізичної каси.")
        elif line.account_id in asset_accounts or ids[line.account_id]["code"].startswith(("10", "13")):
            # A bare GL opening on a fixed asset account would leave the asset register empty.
            expected.setdefault(line.account_id, [ZERO, ZERO])
        side = (line.account_id, line.debit > ZERO)
        if side in sides:
            errors.append("Повтор одного боку рахунку. Об’єднайте однойменні залишки.")
        elif line.account_id in actual and ids.get(line.account_id, {}).get("normal_balance") != "debit_credit":
            errors.append("Розгорнуте сальдо дозволено лише для активно-пасивного рахунку.")
        sides.add(side)
        actual[line.account_id][0] += line.debit
        actual[line.account_id][1] += line.credit
    if len(actual) < 2:
        errors.append("Виберіть щонайменше два різні рахунки.")
    for name, account in cat["roles"].items():
        expected[account][int(name == "payable")] += sums[name]
    if data.stock or data.debts or data.fixed_assets:
        try:
            OpeningDetailsCreate(stock=data.stock, debts=data.debts, fixed_assets=data.fixed_assets)
        except ValueError:
            errors.append("Перевірте повтори товарів на складі, номерів боргів або карток основних засобів.")
    products = {p["id"] for p in cat["products"]}
    warehouses = {p["id"] for p in cat["warehouses"]}
    customers = {p["id"]: p["counterparty_type"] for p in cat["counterparties"]}
    contracts = {(p["id"], p["counterparty_id"]): p for p in cat["contracts"]}
    if any(r.product_id not in products or r.warehouse_id not in warehouses for r in data.stock):
        errors.append("Перевірте товар та склад підприємства.")
    for r in data.debts:
        if r.document_date > data.opening_date:
            errors.append("Дата документа боргу пізніша за дату перенесення.")
        party, kind = ("customer", "sales") if r.item_type == "receivable" else ("supplier", "purchase")
        if customers.get(r.counterparty_id) not in {party, "both"}:
            errors.append("Перевірте контрагента та його роль покупця або постачальника.")
        if r.contract_id is not None:
            contract = contracts.get((r.contract_id, r.counterparty_id))
            # The debt can outlast the contract. Its original start still applies.
            if not contract or contract["contract_type"] not in {kind, "mixed"} or contract["start_date"] > r.document_date:
                errors.append("Перевірте контрагента, вид і дату початку його договору у гривні.")
    assets = {r["id"]: r for r in cat["fixed_assets"]}
    for r in data.fixed_assets:
        card = assets.get(r.fixed_asset_id)
        if not card or card["status"] not in {"draft", "ready_for_commissioning"}:
            errors.append("Виберіть картку основного засобу до введення в експлуатацію.")
            continue
        if r.in_service_date > data.opening_date or Decimal(card["salvage_value"]) > r.original_cost:
            errors.append("Звірте дату введення та первісну і ліквідаційну вартість основного засобу.")
        asset, depreciation = card["asset_account_id"], card["depreciation_account_id"]
        if asset == depreciation or {asset, depreciation}.intersection(cat["roles"].values()):
            errors.append("Рахунки основного засобу та зносу мають відрізнятися від рахунків товарів і боргів.")
        expected[asset][0] += r.original_cost
        expected[depreciation][1] += r.accumulated_depreciation
    for account, amounts in expected.items():
        if actual[account] != amounts:
            code = ids.get(account, {}).get("code", "—")
            errors.append(f"Рахунок {code} не збігається з деталізацією. Очікується Дт {money(amounts[0])}, Кт {money(amounts[1])} грн.")
    return list(dict.fromkeys(errors))


async def check(db, access, data):
    cat = await catalogue(db, access)
    sums = totals(data)
    errors = check_rows(data, cat, sums)
    company_id = access.company.id
    if data.stock:
        if access.company.inventory_valuation_method != "fifo":
            errors.append("Майстер перенесення товарів підтримує метод FIFO.")
        products = [(r.product_id, r.warehouse_id) for r in data.stock]
        if await db.scalar(select(StockLedger.id).join(Document, Document.id == StockLedger.document_id).where(
                StockLedger.company_id == company_id,
                tuple_(StockLedger.product_id, StockLedger.warehouse_id).in_(products),
                or_(Document.status != "reversed", StockLedger.movement_date > data.opening_date)).limit(1)):
            errors.append("Для вибраного товару на складі вже є рухи. Перевірте складські документи та дату.")
    if data.fixed_assets:
        asset_ids = [r.fixed_asset_id for r in data.fixed_assets]
        if await db.scalar(select(FixedAssetOpeningBalance.id).where(
                FixedAssetOpeningBalance.company_id == company_id,
                FixedAssetOpeningBalance.fixed_asset_id.in_(asset_ids)).limit(1)) or await db.scalar(
                select(FixedAssetCommissioning.id).where(FixedAssetCommissioning.company_id == company_id,
                FixedAssetCommissioning.fixed_asset_id.in_(asset_ids), FixedAssetCommissioning.reversal_of_id.is_(None)
                ).limit(1)):
            errors.append("Для вибраної картки вже є історія перенесення або введення в експлуатацію.")
    if cat["blocked_reason"]:
        errors.append(cat["blocked_reason"])
    year = data.opening_date.year
    if await db.scalar(select(YearEndClosing.id).where(
            YearEndClosing.company_id == access.company.id, YearEndClosing.year >= year,
            YearEndClosing.status == "closed").limit(1)):
        errors.append("Рік закрито. Перевірте річне закриття.")
    periods = [p for p in cat["periods"] if p["start_date"] <= data.opening_date <= p["end_date"]]
    if not periods:
        if not data.open_period or not cat["can_open_period"]:
            errors.append("Потрібен відкритий обліковий період або дозвіл на створення місяця.")
    elif len(periods) != 1 or not periods[0]["open"]:
        errors.append("Обліковий період закрито або він неоднозначний. Перевірте дати.")
    response = {k: money(v) for k, v in sums.items()}
    response.update(errors=errors, token=None if errors else ticket(access, data), posted_id=None)
    return response, not periods


async def _stock(db, opening, package):
    if not package or package.stock_document_id is None:
        return [], True
    cid, doc_id = opening.company_id, package.stock_document_id
    receipt = await db.scalar(select(Document).options(selectinload(Document.lines)).where(
        Document.company_id == cid, Document.id == doc_id))
    if not receipt:
        return [], False
    movements = await _rows(db, StockLedger, cid, StockLedger.document_id == doc_id)
    lots = await _rows(db, StockLot, cid, StockLot.source_document_id == doc_id)
    expected = {(r.id, r.product_id, r.warehouse_id, r.quantity) for r in receipt.lines}
    actual = {(m.document_line_id, m.product_id, m.warehouse_id, m.quantity) for m in movements
              if m.movement_date == opening.opening_date and m.movement_type == "receipt"}
    values = {(r.id, r.product_id, r.warehouse_id, r.quantity, r.price) for r in receipt.lines}
    # Later issues change remaining_quantity, never the original FIFO layer.
    layers = {(r.source_document_line_id, r.product_id, r.warehouse_id, r.original_quantity, r.unit_cost)
              for r in lots if r.received_date == opening.opening_date}
    checked = (receipt.status == "posted" and receipt.document_type == "receipt"
               and receipt.document_date == opening.opening_date and expected == actual
               and len(expected) == len(movements) == len(lots) > 0 and layers == values)
    rows = [dict(product_id=r.product_id, warehouse_id=r.warehouse_id, quantity=format(r.quantity, ".4f"),
                 unit_cost=format(r.price, ".4f")) for r in receipt.lines]
    return rows, checked


async def history(db, company_id, opening):
    journal = await db.scalar(select(JournalEntry).options(selectinload(JournalEntry.lines)).where(
        JournalEntry.id == opening.journal_entry_id, JournalEntry.company_id == company_id
    ).execution_options(populate_existing=True))
    if journal is None:
        raise OpeningBalanceError("Journal missing")
    package = await db.scalar(select(OpeningBalanceDetail).where(
        OpeningBalanceDetail.company_id == company_id, OpeningBalanceDetail.opening_balance_id == opening.id))
    stock, stock_ok = await _stock(db, opening, package)
    debt_items = await _rows(db, CounterpartyOpenItem, company_id, CounterpartyOpenItem.opening_balance_id == opening.id)
    assets = await _rows(db, FixedAssetOpeningBalance, company_id, FixedAssetOpeningBalance.opening_balance_id == opening.id)
    content = dict(
        opening_date=opening.opening_date.isoformat(), description=opening.description,
        lines=[dict(account_id=r.account_id, debit=money(r.debit), credit=money(r.credit))
               for r in sorted(journal.lines, key=lambda x: x.line_no)],
        stock=stock,
        debts=[dict(counterparty_id=r.counterparty_id, reference=r.opening_reference, amount=money(r.original_amount),
                    contract_id=r.contract_id, document_date=r.document_date.isoformat(),
                    due_date=r.due_date.isoformat(), item_type=r.item_type.value) for r in debt_items],
        fixed_assets=[dict(fixed_asset_id=r.fixed_asset_id, acquisition_date=r.acquisition_date.isoformat(),
                          in_service_date=r.in_service_date.isoformat(), original_cost=money(r.original_cost),
                          accumulated_depreciation=money(r.accumulated_depreciation)) for r in assets],
    )
    debit = sum((r.debit for r in journal.lines), ZERO)
    credit = sum((r.credit for r in journal.lines), ZERO)
    source = re.fullmatch(r"ow1:([0-9]{1,19}[.][0-9]{2}):([0-9]{1,19}[.][0-9]{2}):[a-f0-9]{64}", opening.request_key)
    content.update(source_debit=source[1] if source else None, source_credit=source[2] if source else None)
    matched = False
    if source and journal.status == "posted":
        # Reconstruct the initial controls from the stored journal and original subledger records.
        try:
            restored = Input.model_validate(content)
            matched = (identity(company_id, restored) == opening.request_key
                       and journal.entry_date == opening.opening_date and journal.opening_balance_id == opening.id
                       and journal.reversal_of_id is None and journal.description == opening.description
                       and journal.created_by == opening.created_by and journal.posted_at is not None
                       and debit == credit == restored.source_debit == restored.source_credit > 0
                       and all(r.status != "cancelled" and r.currency_code == "UAH" for r in debt_items)
                       and bool(package) == bool(stock or debt_items or assets) and stock_ok)
        except ValueError:
            matched = False
    return dict(**content, id=opening.id, journal_entry_id=journal.id, status=journal.status.value,
                debit=money(debit), credit=money(credit), matched=matched)


async def overview(db, access):
    result = await catalogue(db, access)
    company_id = access.company.id
    records = await _rows(db, OpeningBalance, company_id)
    result["history"] = [await history(db, company_id, opening) for opening in reversed(records)]
    return result


async def submit(db, access, data):
    access.check(*READ, *POST)
    company_id = access.company.id
    if not data.confirm or not hmac.compare_digest(ticket(access, data), data.token):
        raise HTTPException(409, "Повторіть звірку перед проведенням.")
    # Serialize repeat confirmations from multiple tabs before checking for prior openings.
    await db.scalar(select(Company.id).where(Company.id == company_id).with_for_update())
    key = identity(company_id, data)
    existing = await db.scalar(select(OpeningBalance).where(
        OpeningBalance.company_id == company_id, OpeningBalance.request_key == key))
    reply, create_period = await check(db, access, data)
    if existing is not None:
        if not (await history(db, company_id, existing))["matched"]:
            raise OpeningBalanceError("Cannot replay a changed or reversed cutover")
        reply.update(posted_id=existing.id, errors=[], token=None)
        return reply, False
    if reply["errors"]:
        return reply, False

    from app.services.desktop_backup import before_opening
    if create_period:
        access.check("accounting.periods.manage")
    try:
        await before_opening(db, company_id)
    except HTTPException as exc:
        if exc.status_code == 403:
            raise
        reply.update(errors=["Не вдалося створити резервну копію. Перевірте Налаштування → Резервні копії."],
                     token=None)
        return reply, False
    if create_period:
        day = data.opening_date
        await ensure_year_not_closed(db, company_id, day.year)
        db.add(AccountingPeriod(company_id=company_id, year=day.year, month=day.month,
                                start_date=day.replace(day=1),
                                end_date=day.replace(day=calendar.monthrange(day.year, day.month)[1]),
                                status="open", is_locked=False))
        await db.flush()
    request = OpeningBalanceCreate(request_key=key, description=data.description,
                                   opening_date=data.opening_date, lines=data.lines)
    opening = await create_opening_balance(db, company_id, access.actor_id, request)
    await post_opening_balance(db, company_id, opening.id)
    if data.stock or data.debts or data.fixed_assets:
        details = OpeningDetailsCreate(stock=data.stock, debts=data.debts, fixed_assets=data.fixed_assets)
        await attach_opening_details(db, company_id=company_id, opening_balance_id=opening.id,
                                     created_by=access.actor_id, data=details)
    await db.flush()
    if not (await history(db, company_id, opening))["matched"]:
        raise OpeningBalanceError("Opening registers do not match preview")
    reply.update(posted_id=opening.id, token=None)
    return reply, True

"""Read-only reports. Reauthorize and reproduce the reviewed result on every export."""
from hmac import compare_digest
from typing import Literal

from fastapi import APIRouter, Depends, HTTPException, Response
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import HTMLResponse
from sqlalchemy import select, text

from app.api.v1.management import Id, ManagementRoute, Session, Viewer, _SALES, internal_panel
from app.models.account import Account
from app.models.counterparty import Counterparty
from app.models.product import Product
from app.models.warehouse import Warehouse
from app.schemas.reports import Export, FILTERS, Report
from app.services import reports_debt, reports_stock, reports_finance as finance
from app.services.management import fingerprint
from app.services.management_analysis import ManagementError
from app.services.reports_export import MIME, render
from app.services.treasury import today


class ReportsRoute(ManagementRoute):
    invalid_input = "Перевірте тип звіту, фільтри і період до 366 календарних днів."
    unavailable = "Звіт тимчасово недоступний."


router = APIRouter(tags=["Звіти"], route_class=ReportsRoute)
prefix = "/companies/{company_id}/reports"
BOOKS = ("accounts.read", "documents.read", "payments.read")
REPORTS = {
    "cash": ("Рух коштів", "Каса й банк у гривневому еквіваленті за рахунками 30 і 31.",
             (*BOOKS, "cash_desks.read", "bank_accounts.read"), finance.accounting),
    "statement": ("Виписка за контрагентом", "Початковий борг, документи, оплати та зміни за період.",
                  reports_debt.PERMISSIONS, reports_debt.debt_report),
    "aging": ("Строки заборгованості", "Непогашені суми та прострочення на кінець періоду.",
              reports_debt.PERMISSIONS, reports_debt.debt_report),
    "sales": ("Продажі та рентабельність", "Чистий дохід, собівартість і маржа за товаром та покупцем.",
              _SALES, finance.analysis),
    "stock": ("Залишки запасів", "Кількість і собівартість запасів у розрізі складів.",
              reports_stock.PERMISSIONS, reports_stock.stock_report),
    "movements": ("Рух запасів", "Складські операції й зміни вартості за період.",
                  reports_stock.PERMISSIONS, reports_stock.stock_report),
    "trial": ("Оборотно-сальдова відомість", "Залишки та обороти за рахунками обліку.",
              ("accounts.read",), finance.accounting),
    "ledger": ("Журнал проводок", "Проведені записи разом зі сторно на дату їх обліку.",
               BOOKS, finance.accounting),
    "vat": ("Контроль ПДВ", "ПН і РК за датою документа, події та облік за даними на час перегляду.",
            ("accounts.read", "documents.read"), finance.vat),
    "management": ("Доходи та витрати", "Фінансовий результат за статтями управлінського обліку.",
                   (), finance.analysis),
}
DIMENSIONS = {
    "account_id": ("accounts", Account, "Рахунок"),
    "warehouse_id": ("warehouses", Warehouse, "Склад"),
    "product_id": ("products", Product, "Товар"),
    "counterparty_id": ("counterparties", Counterparty, "Контрагент"),
}


async def readonly(db: Session):
    await db.execute(text("SET TRANSACTION READ ONLY"))


protected = [Depends(readonly)]


@router.get("/reports/panel", response_class=HTMLResponse)
async def panel():
    return internal_panel("reports")


async def _options(db, cid, model, key=None, *, cash=False):
    stmt = select(model.id, model.name).where(model.company_id == cid)
    if key is not None:
        stmt = stmt.where(model.id == key)
    if model is Account:
        stmt = stmt.add_columns(model.code).order_by(model.code)
        if cash:
            stmt = stmt.where(model.code.startswith("30") | model.code.startswith("31"))
    if model is Product:
        stmt = stmt.add_columns(model.sku)
    results = []
    for item in await db.execute(stmt.order_by(model.name, model.id)):
        option = dict(id=item.id, name=item.name)
        if model is Account:
            option.update(name=f"{item.code} · {item.name}", code=item.code)
        if model is Product:
            option.update(name=f"{item.name} · {item.sku}")
        results.append(option)
    return results


@router.get(prefix + "/catalog", dependencies=protected)
async def catalog(company_id: Id, db: Session, access: Viewer):
    day = today()
    available = [dict(kind=kind, title=title, description=note, filters=FILTERS[kind])
                 for kind, (title, note, required, _) in REPORTS.items() if access.rights.issuperset(required)]
    dimensions = {d for r in available for d in r["filters"]}
    options = {name: await _options(db, company_id, model) if field in dimensions else []
               for field, (name, model, _) in DIMENSIONS.items()}
    return dict(company_id=company_id, company_name=access.company.name, today=day,
                start=day.replace(day=1), reports=available, **options)


async def _build(db, access, spec):
    cid = access.company.id
    title, _, required, read = REPORTS[spec.kind]
    access.check(*required)
    filters = []
    for field in FILTERS[spec.kind]:
        key = getattr(spec, field)
        if key is None:
            continue
        if field == "side":
            filters.append("Покупці" if key == "customer" else "Постачальники")
            continue
        _, model, label = DIMENSIONS[field]
        items = await _options(db, cid, model, key, cash=spec.kind == "cash")
        if not items:
            raise ManagementError("Вибране значення недоступне для цього звіту.")
        filters.append(f"{label} · {items[0]['name']} (№{key})")
    result = await read(db, cid, spec)
    result.update(company_id=cid, company_name=access.company.name, kind=spec.kind, title=title,
                  start=spec.start.isoformat(), end=spec.end.isoformat(), filters=filters)
    return {**result, "hash": fingerprint(result)}


@router.post(prefix + "/query", dependencies=protected)
async def query(company_id: Id, db: Session, access: Viewer, data: Report):
    return await _build(db, access, data)


@router.post(prefix + "/export/{fmt}", dependencies=protected)
async def export(company_id: Id, fmt: Literal["xlsx", "pdf", "csv"], db: Session, access: Viewer, data: Export):
    result = await _build(db, access, data)
    if not compare_digest(result["hash"], data.hash):
        raise HTTPException(409, "Дані звіту змінилися. Перегляньте новий результат перед експортом.")
    payload = await run_in_threadpool(render, result, fmt)
    name = f"erp-{company_id}-{data.kind}-{data.start}-{data.end}.{fmt}"
    return Response(payload, media_type=MIME[fmt], headers={"Content-Disposition": f'attachment; filename="{name}"'})

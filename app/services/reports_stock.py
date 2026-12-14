"""Read-only stock history. Quantities and costs have different source ledgers."""
from dataclasses import dataclass, field
from datetime import date
from decimal import Decimal as D, localcontext

from sqlalchemy import and_, exists, or_, select
from sqlalchemy.orm import aliased

from app.models.document import Document
from app.models.document_line import DocumentLine
from app.models.inventory_cost_entry import InventoryCostEntry as Cost
from app.models.moving_average_movement import MovingAverageMovement as Average
from app.models.opening_balance_detail import OpeningBalanceDetail as Opening
from app.models.product import Product
from app.models.purchase_landed_cost_valuation_event import PurchaseLandedCostValuationEvent as Landed
from app.models.purchase_value_correction_fifo_impact_event import PurchaseValueCorrectionFifoImpactEvent as FifoDelta
from app.models.purchase_value_correction_moving_average_replay_event import (
    PurchaseValueCorrectionMovingAverageReplayEvent as AverageDelta,
)
from app.models.sales_return_cost_restoration_event import SalesReturnCostRestorationEvent as Restoration
from app.models.stock_balance import StockBalance
from app.models.stock_ledger import StockLedger as Ledger
from app.models.stock_lot import StockLot as Lot
from app.models.trade_return_event import TradeReturnEvent as Return
from app.models.warehouse import Warehouse
from app.models.warehouse_transfer_line import WarehouseTransferLine as Transfer
from app.models.warehouse_transfer_valuation_layer import WarehouseTransferValuationLayer as Layer
from app.services.management_analysis import ManagementError
from app.services.reports_common import metric, money, report, row


PERMISSIONS = ("products.read", "warehouse.read", "documents.read", "trade_documents.read")
ZERO = D(0)
METHODS = {"fifo": "FIFO", "weighted_average_moving": "Рухома середня"}
STOCK = [
    ("product", "Номенклатура", "text"), ("warehouse", "Склад", "text"),
    ("unit", "Од.", "text"), ("opening", "На початок", "qty"),
    ("received", "Прихід", "qty"), ("issued", "Видаток", "qty"),
    ("closing", "На кінець", "qty"), ("unit_cost", "Середня ціна, грн", "money"),
    ("value", "Вартість, грн", "money"),
]
MOVEMENTS = [
    ("date", "Дата", "date"), ("document", "Документ", "text"),
    ("operation", "Операція", "text"), ("product", "Номенклатура", "text"),
    ("warehouse", "Склад", "text"), ("unit", "Од.", "text"),
    ("quantity", "Зміна кількості", "qty"), ("value", "Зміна вартості, грн", "money"),
    ("issued_cost", "Собівартість вибуття, грн", "money"),
]


def _check(condition):
    if not condition:
        raise ManagementError("Перевірте складські рухи, їхні документи й джерела собівартості.")


def _filtered(stmt, spec, model):
    if spec.product_id is not None:
        stmt = stmt.where(model.product_id == spec.product_id)
    if spec.warehouse_id is not None:
        stmt = stmt.where(model.warehouse_id == spec.warehouse_id)
    return stmt


def _history(company, spec):
    # The original return and transfer also identify the mirror movement.
    # A restoration can be reversed and replaced without a new physical receipt.
    mirror, cancelled = aliased(Return), aliased(Restoration)
    latest = (select(Restoration.id).where(
        Restoration.company_id == company, Restoration.trade_return_event_id == Return.id,
        Restoration.reversal_of_id.is_(None), Restoration.restoration_date <= spec.end,
    ).order_by(Restoration.id.desc()).limit(1).correlate(Return).scalar_subquery())
    query = (
        select(Ledger, Product, Warehouse, Document, DocumentLine, Lot, Cost, Average,
               Return, Restoration, Transfer, Layer, Opening.opening_balance_id,
               mirror.return_date, cancelled.id)
        .select_from(Ledger)
        .outerjoin(Product, and_(Product.id == Ledger.product_id, Product.company_id == company))
        .outerjoin(Warehouse, and_(Warehouse.id == Ledger.warehouse_id, Warehouse.company_id == company))
        .outerjoin(Document, and_(Document.id == Ledger.document_id, Document.company_id == company))
        .outerjoin(DocumentLine, and_(DocumentLine.id == Ledger.document_line_id,
                                       DocumentLine.document_id == Document.id))
        .outerjoin(Lot, and_(Lot.source_document_line_id == Ledger.document_line_id,
                             Lot.company_id == company))
        .outerjoin(Cost, and_(Cost.document_line_id == Ledger.document_line_id,
                              Cost.company_id == company))
        .outerjoin(Return, and_(Return.return_document_line_id == Ledger.document_line_id,
                                Return.company_id == company, Return.reversal_of_id.is_(None)))
        .outerjoin(Restoration, and_(Restoration.company_id == company, Restoration.id == latest))
        .outerjoin(mirror, and_(mirror.company_id == company, mirror.reversal_of_id == Return.id,
                                mirror.return_date <= spec.end))
        .outerjoin(cancelled, and_(cancelled.company_id == company, cancelled.reversal_of_id == Restoration.id,
                                   cancelled.restoration_date <= spec.end))
        .outerjoin(Average, and_(Average.company_id == company,
                                 Average.document_line_id == Ledger.document_line_id,
                                 Average.movement_type == Ledger.movement_type,
                                 Average.movement_date == Ledger.movement_date,
                                 or_(Return.direction.is_(None), Return.direction != "sale")))
        .outerjoin(Transfer, and_(Transfer.company_id == company,
                                  Transfer.issue_document_line_id == Ledger.document_line_id))
        .outerjoin(Layer, and_(Layer.company_id == company,
                               Layer.destination_receipt_document_line_id == Ledger.document_line_id))
        .outerjoin(Opening, and_(Opening.company_id == company, Opening.stock_document_id == Ledger.document_id))
        .where(Ledger.company_id == company, Ledger.movement_date <= spec.end)
        .order_by(Ledger.movement_date, Ledger.id)
    )
    return _filtered(query, spec, Ledger)


@dataclass
class _Move:
    day: date
    key: tuple[int, int]
    operation: str
    document: str
    quantity: D
    value: D | None
    issued_cost: D | None
    details: dict
    method: str | None = None


def _physical(record):
    (entry, product, warehouse, doc, line, lot, cost, avg, trade, restore, transfer,
     layer, opening, mirror_date, cancelled_id) = record
    _check(product and warehouse and doc and line and doc.status in ("posted", "reversed"))
    qty = entry.quantity
    reverse = entry.movement_type == "reversal"
    kind = doc.document_type
    key = product.id, warehouse.id
    _check(key == (line.product_id, line.warehouse_id) and qty.is_finite() and qty)
    signed = -line.quantity if kind == "issue" else line.quantity
    _check(qty == (-signed if reverse else signed))
    if reverse:
        # A sales return is reversed by a separate TradeReturnEvent, not by
        # switching the underlying warehouse receipt out of 'posted'.
        if trade and trade.direction == "sale":
            _check(entry.movement_date == mirror_date)
        else:
            _check(doc.status == "reversed")
        _check(entry.movement_date >= doc.document_date)
    else:
        _check(entry.movement_type == kind and entry.movement_date == doc.document_date)
    labels = {"receipt": "Надходження", "issue": "Вибуття", "adjustment": "Зміна кількості"}
    _check(kind in labels)
    label = labels[kind]
    details = {"Рух": str(entry.id), "Документ": str(doc.id), "Рядок": str(line.id)}
    if opening is not None:
        label = "Початковий залишок"
        details["Введення залишків"] = str(opening)
    if trade:
        _check(trade.return_document_id == doc.id and trade.returned_quantity == abs(qty)
               and (trade.product_id, trade.return_warehouse_id) == key)
        label = "Повернення від покупця" if trade.direction == "sale" else "Повернення постачальнику"
        details["Повернення"] = str(trade.id)
    if transfer:
        _check(transfer.issue_document_id == doc.id and transfer.quantity == abs(qty)
               and (transfer.product_id, transfer.source_warehouse_id) == key)
        label = "Переміщення зі складу"
        details["Рядок переміщення"] = str(transfer.id)
    if layer:
        _check(layer.destination_receipt_document_id == doc.id and layer.quantity == abs(qty)
               and (layer.product_id, layer.destination_warehouse_id) == key)
        label = "Переміщення на склад"
        details["Рядок переміщення"] = str(layer.transfer_line_id)
        details["Шар оцінки"] = str(layer.id)

    # Never use the sales price, today's average or the lot's remaining quantity.
    amount = method = None
    if trade and trade.direction == "sale":
        if restore and (cancelled_id is None or mirror_date is not None):
            _check(restore.restored_quantity == abs(qty))
            method, amount = restore.valuation_method, restore.restored_valuation_amount
            details["Відновлення собівартості"] = str(restore.id)
            if cancelled_id is not None:
                details["Сторно відновлення"] = str(cancelled_id)
    elif kind == "issue" and cost:
        _check(cost.document_id == doc.id and cost.quantity == abs(qty))
        method, amount = cost.valuation_method, cost.valuation_amount
        details["Оцінка вибуття"] = str(cost.id)
        details["Проведена собівартість, грн"] = money(-cost.cost_amount if reverse else cost.cost_amount)
    elif kind == "receipt" and lot:
        _check(lot.source_document_id == doc.id and lot.original_quantity == abs(qty)
               and (lot.product_id, lot.warehouse_id) == key)
        method, amount = "fifo", lot.original_quantity * lot.unit_cost
        details["Партія FIFO"] = str(lot.id)
    if avg:
        _check(avg.document_id == doc.id and (avg.product_id, avg.warehouse_id) == key
               and avg.quantity_delta == qty and avg.value_delta * qty >= 0)
        _check(method in (None, "weighted_average_moving") and amount in (None, abs(avg.value_delta)))
        method, amount = "weighted_average_moving", abs(avg.value_delta)
        details["Рух середньої собівартості"] = str(avg.id)
    if layer:
        _check(method in (None, layer.valuation_method) and amount in (None, layer.valuation_amount))
        method, amount = layer.valuation_method, layer.valuation_amount
    _check(amount is None or (amount.is_finite() and amount >= 0 and method in METHODS))
    value = None if amount is None else (amount if qty > 0 else -amount)
    issued = (None if value is None else -value) if kind == "issue" else ZERO
    return _Move(entry.movement_date, key, ("Сторно · " if reverse else "") + label,
                 doc.number, qty, value, issued, details, method)


def _correction(event, key):
    reverse = event.reversal_of_id is not None
    method = None
    if isinstance(event, Landed):
        label = "Додаткові витрати"
        destination = event.destination_kind
        delta = -event.amount if reverse else event.amount
        details = {"Проводка": str(event.journal_entry_id)}
    else:
        _check(event.currency_code == "UAH")
        label = "Зміна закупівельної вартості"
        details = {"Розподіл коригування": str(event.purchase_value_correction_allocation_event_id)}
        if isinstance(event, FifoDelta):
            method = "fifo"
            destination = event.destination_kind
            delta = event.corrected_base_amount - event.original_base_amount
            if reverse:
                delta = -delta
            details["Партія FIFO"] = str(event.stock_lot_id)
        else:
            method = "weighted_average_moving"
            destination = event.effect_kind
            # MA reversal already interchanges the original and corrected bases.
            delta = event.valuation_delta
    _check(destination in ("on_hand", "issued") and delta.is_finite())
    on_hand = destination == "on_hand"
    label += " · " + ("залишок" if on_hand else "вибуття")
    if reverse:
        details["Сторнована подія"] = str(event.reversal_of_id)
    details["Реєстр"] = event.__tablename__
    return _Move(event.recognition_date, key, ("Сторно · " if reverse else "") + label,
                 f"Подія №{event.id}", ZERO, delta if on_hand else ZERO,
                 ZERO if on_hand else delta, details, method)


def _add(a, b):
    return None if a is None or b is None else a + b


def _qty(x):
    return format(x, ".4f")


@dataclass
class _Stock:
    opening: D = ZERO
    opening_value: D | None = ZERO
    received: D = ZERO
    received_value: D | None = ZERO
    issued: D = ZERO
    issued_value: D | None = ZERO
    cost: D | None = ZERO
    correction: D = ZERO
    methods: set = field(default_factory=set)
    active: bool = False

    def apply(self, move, start):
        if move.method:
            self.methods.add(METHODS[move.method])
        if move.day < start:
            self.opening += move.quantity
            self.opening_value = _add(self.opening_value, move.value)
            return
        self.active = True
        self.cost = _add(self.cost, move.issued_cost)
        if move.quantity > 0:
            self.received += move.quantity
            self.received_value = _add(self.received_value, move.value)
        elif move.quantity < 0:
            self.issued -= move.quantity
            self.issued_value = _add(self.issued_value, -move.value if move.value is not None else None)
        else:
            self.correction += move.value

    @property
    def closing(self):
        return self.opening + self.received - self.issued

    @property
    def value(self):
        total = _add(self.opening_value, self.received_value)
        return None if total is None or self.issued_value is None else total - self.issued_value + self.correction


def _build(spec, items, moves, balances):
    totals = {key: _Stock() for key in items}
    rows, warnings = [], []
    for move in sorted(moves, key=lambda x: x.day):
        _check(move.key in items)
        totals[move.key].apply(move, spec.start)
        if spec.kind != "movements" or move.day < spec.start:
            continue
        values = dict(items[move.key], date=move.day.isoformat(), operation=move.operation,
                      document=move.document, quantity=_qty(move.quantity), value=money(move.value),
                      issued_cost=money(move.issued_cost))
        details = dict(move.details)
        details["Номенклатура"] = str(move.key[0])
        details["Склад"] = str(move.key[1])
        details["Метод"] = METHODS.get(move.method)
        details["Точна зміна вартості, грн"] = format(move.value, ".8f") if move.value is not None else None
        details["Точна собівартість вибуття, грн"] = (
            format(move.issued_cost, ".8f") if move.issued_cost is not None else None)
        if move.quantity and move.value is not None:
            details["Оцінка одиниці, грн"] = format(move.value / move.quantity, ".8f")
        rows.append(row(values, details=details))

    if any(b != (totals[k].closing if k in totals else ZERO) for k, b in balances.items()):
        warnings.append("Кількість за рухами відрізняється від поточних складських залишків. Звірте регістри.")
    opening = received = issued = final = ZERO
    for key in sorted(items, key=lambda k: (items[k]["product"], items[k]["warehouse"], k)):
        s = totals[key]
        if not s.active and s.opening == 0 and s.opening_value == 0:
            continue
        opening = _add(opening, s.opening_value)
        received = _add(received, s.received_value)
        issued = _add(issued, s.cost)
        final = _add(final, s.value)
        if s.value is None:
            warnings.append("Для частини рухів бракує історичної оцінки. Залежні суми залишені порожніми.")
        elif s.value < 0 or (s.closing == 0 and money(s.value) != "0.00"):
            warnings.append("Вартість не узгоджується з фізичним залишком. Звірте оцінки та коригування.")
        if s.opening < 0 or s.closing < 0:
            warnings.append("Виявлено від’ємну кількість на межі періоду. Перевірте дати документів.")
        if spec.kind == "stock":
            unit = s.value / s.closing if s.closing > 0 and s.value is not None else None
            values = dict(items[key], opening=_qty(s.opening), received=_qty(s.received),
                          issued=_qty(s.issued), closing=_qty(s.closing), unit_cost=money(unit),
                          value=money(s.value))
            rows.append(row(values, details={
                "Номенклатура": str(key[0]), "Склад": str(key[1]),
                "Метод": ", ".join(sorted(s.methods)) or None,
                "На початок, грн": money(s.opening_value), "Прихід, грн": money(s.received_value),
                "Видаток, грн": money(s.issued_value), "Зміна оцінки залишку, грн": money(s.correction),
                "Собівартість вибуття, грн": money(s.cost),
            }))

    return report(STOCK if spec.kind == "stock" else MOVEMENTS, rows, [
        metric("На початок", money(opening)), metric("Прихід", money(received)),
        metric("Собівартість вибуття", money(issued)), metric("На кінець", money(final)),
    ], warnings)


async def stock_report(db, company_id: int, spec) -> dict:
    _check(spec.kind in {"stock", "movements"} and spec.start <= spec.end)
    with localcontext() as context:
        context.prec = 48
        items, moves, originals, reversed_lines = {}, [], set(), set()
        for record in await db.execute(_history(company_id, spec)):
            entry, product, warehouse = record[:3]
            move = _physical(record)
            line = entry.document_line_id
            if entry.movement_type == "reversal":
                _check(line in originals and line not in reversed_lines)
                reversed_lines.add(line)
            else:
                _check(line not in originals)
                originals.add(line)
            items[move.key] = dict(product=f"{product.name} · {product.sku}",
                                   warehouse=warehouse.name, unit=product.base_uom_code)
            moves.append(move)

        for model in (FifoDelta, AverageDelta, Landed):
            dimension = Lot if model is FifoDelta else model
            statement = select(model, dimension.product_id, dimension.warehouse_id)
            if model is FifoDelta:
                statement = statement.join(Lot, and_(Lot.id == model.stock_lot_id, Lot.company_id == company_id))
            statement = statement.where(model.company_id == company_id, model.recognition_date <= spec.end)
            statement = _filtered(statement, spec, dimension).order_by(model.id)
            for event, product, warehouse in await db.execute(statement):
                moves.append(_correction(event, (product, warehouse)))

        # A current balance is comparable only if there are no later ledger rows.
        later = exists(select(Ledger.id).where(
            Ledger.company_id == company_id, Ledger.product_id == StockBalance.product_id,
            Ledger.warehouse_id == StockBalance.warehouse_id, Ledger.movement_date > spec.end,
        ))
        statement = select(StockBalance).where(StockBalance.company_id == company_id, ~later)
        balances = await db.scalars(_filtered(statement, spec, StockBalance))
        return _build(spec, items, moves, {(b.product_id, b.warehouse_id): b.quantity for b in balances})

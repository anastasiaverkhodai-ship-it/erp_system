"""Read-only sales dimensions for the verified, signed management ledger."""
from collections import defaultdict
from dataclasses import dataclass
from decimal import Decimal
from itertools import batched

from sqlalchemy import and_, func, or_, select
from sqlalchemy.orm import aliased

from app.models.accounting_rule import AccountingRule
from app.models.accounting_rule_line import AccountingRuleLine as Rule
from app.models.counterparty import Counterparty as Buyer
from app.models.document import Document
from app.models.document_line import DocumentLine as Item
from app.models.inventory_cost_entry import InventoryCostEntry as Cost
from app.models.invoice_fulfillment_allocation import InvoiceFulfillmentAllocation as Allocation
from app.models.journal_entry import JournalEntry as Entry
from app.models.product import Product
from app.models.purchase_landed_cost_valuation_event import PurchaseLandedCostValuationEvent as Landed
from app.models.purchase_value_correction_fifo_impact_event import PurchaseValueCorrectionFifoImpactEvent as FIFO
from app.models.purchase_value_correction_moving_average_replay_event import (
    PurchaseValueCorrectionMovingAverageReplayEvent as Average,
)
from app.models.sales_recognition_event import SalesRecognitionEvent as Sale
from app.models.sales_return_cost_restoration_event import SalesReturnCostRestorationEvent as Restoration
from app.models.sales_return_recognition_event import SalesReturnRecognitionEvent as Returned
from app.models.tax_invoice_correction_line import TaxInvoiceCorrectionLine as Correction
from app.models.tax_recognition_event import TaxRecognitionEvent as Tax
from app.models.trade_document import TradeDocument as Trade
from app.models.trade_fulfillment_line import TradeFulfillmentLine as Shipment
from app.models.trade_return_event import TradeReturnEvent as Return
from app.models.trade_value_correction_event import TradeValueCorrectionEvent as ValueChange
from app.models.vat_advance_bridge_event import VatAdvanceBridgeEvent as Bridge
from app.services.management_analysis import ManagementError, _cents, _money, _percent


@dataclass(frozen=True)
class _Dimensions:
    product_id: int | None = None
    product: str | None = None
    customer_id: int | None = None
    customer: str | None = None
    invoice_id: int | None = None
    document_id: int | None = None


def _revenue(company_id):
    """Sales, VAT and returns share one allocation. Never join *all* sales of one shipment."""
    order = aliased(Trade)
    allocation = func.coalesce(Sale.invoice_fulfillment_allocation_id,
                               Tax.invoice_fulfillment_allocation_id, Bridge.invoice_fulfillment_allocation_id)
    return (select(Entry.id, Product.id, Product.name, Buyer.id, Buyer.name, Trade.id, Shipment.warehouse_document_id)
            .select_from(Entry).where(Entry.company_id == company_id)
            .outerjoin(Correction, and_(Correction.company_id == company_id,
                                       Correction.id == Entry.tax_invoice_correction_line_id))
            .outerjoin(ValueChange, and_(ValueChange.company_id == company_id,
                                        ValueChange.id == Correction.trade_value_correction_event_id,
                                        ValueChange.direction == "sale", ValueChange.currency_code == "UAH"))
            .outerjoin(Returned, and_(Returned.company_id == company_id, Returned.id == func.coalesce(
                Entry.sales_return_recognition_event_id, Correction.sales_return_recognition_event_id)))
            .outerjoin(Return, and_(Return.company_id == company_id, Return.direction == "sale",
                                   Return.id == Returned.trade_return_event_id))
            .outerjoin(Sale, and_(Sale.company_id == company_id, Sale.id == func.coalesce(
                Entry.sales_recognition_event_id, Returned.sales_recognition_event_id)))
            .outerjoin(Tax, and_(Tax.company_id == company_id, Tax.id == Entry.tax_recognition_event_id))
            .outerjoin(Bridge, and_(Bridge.company_id == company_id, Bridge.id == Entry.vat_advance_bridge_event_id))
            .outerjoin(Allocation, and_(Allocation.company_id == company_id, Allocation.id == allocation))
            .outerjoin(Shipment, and_(Shipment.company_id == company_id, Shipment.id == Allocation.fulfillment_line_id))
            .outerjoin(order, and_(order.company_id == company_id, order.id == Shipment.trade_document_id,
                                  order.kind == "order", order.direction == "sale"))
            .join(Trade, and_(Trade.company_id == company_id, Trade.direction == "sale", Trade.kind == "invoice",
                              Trade.currency_code == "UAH", Trade.id == func.coalesce(
                                  Allocation.invoice_id, ValueChange.trade_document_id)))
            .join(Product, and_(Product.company_id == company_id,
                                Product.id == func.coalesce(Allocation.product_id, ValueChange.product_id)))
            .join(Buyer, and_(Buyer.company_id == company_id, Buyer.id == Trade.counterparty_id))
            .where(or_(Allocation.id.is_(None), order.counterparty_id == Buyer.id),
                   or_(Returned.id.is_(None), Return.original_fulfillment_line_id == Shipment.id)))


def _cost_links(company_id):
    """A COGS correction references a particular historical issue, not today's stock."""
    # Same sign as the original COGS line in journal_entries (NUMERIC(18, 2)).
    delta = func.coalesce(-Restoration.restored_cost_amount, Landed.amount,
                          Average.corrected_valuation_amount - Average.original_valuation_amount,
                          FIFO.corrected_base_amount - FIFO.original_base_amount)
    return (select(Entry.id, Entry.document_id, Entry.accounting_rule_id, Cost.document_id.label("issue_id"),
                   func.round(delta, 2).label("original_amount"),
                   Cost.document_line_id.label("issue_line"), Return.original_fulfillment_line_id.label("returned"),
                   Restoration.id.label("restoration"), func.coalesce(Average.product_id, Landed.product_id).label("product"))
            .select_from(Entry).where(Entry.company_id == company_id)
            .outerjoin(Restoration, and_(Restoration.company_id == company_id,
                                        Restoration.id == Entry.sales_return_cost_restoration_event_id))
            .outerjoin(Return, and_(Return.company_id == company_id, Return.direction == "sale",
                                   Return.id == Restoration.trade_return_event_id))
            .outerjoin(Average, and_(Average.company_id == company_id, Average.effect_kind == "issued",
                                    Average.currency_code == "UAH",
                                    Average.id == Entry.purchase_value_correction_ma_replay_event_id))
            .outerjoin(FIFO, and_(FIFO.company_id == company_id, FIFO.destination_kind == "issued",
                                 FIFO.currency_code == "UAH",
                                 FIFO.id == Entry.purchase_value_correction_fifo_impact_event_id))
            .outerjoin(Landed, and_(Landed.company_id == company_id, Landed.destination_kind == "issued",
                                   Landed.journal_entry_id == Entry.id))
            .outerjoin(Cost, and_(Cost.company_id == company_id, or_(
                Cost.id == func.coalesce(Restoration.inventory_cost_entry_id, Average.source_inventory_cost_entry_id,
                                         Landed.inventory_cost_entry_id),
                and_(Cost.document_id == FIFO.issue_document_id, Cost.document_line_id == FIFO.issue_document_line_id)))))


def _issues(company_id):
    return (select(Document.id.label("doc"), Document.accounting_rule_id.label("rule"), Item.id.label("item"),
                   Shipment.id.label("shipment"), Cost.cost_amount, Product.id.label("product_id"),
                   Product.name.label("product"), Buyer.id.label("customer_id"), Buyer.name.label("customer"))
            .select_from(Document).where(Document.company_id == company_id, Document.document_type == "issue")
            .join(Item, Item.document_id == Document.id)
            .outerjoin(Cost, and_(Cost.company_id == company_id, Cost.document_id == Document.id,
                                 Cost.document_line_id == Item.id, Cost.quantity == Item.quantity))
            .outerjoin(Product, and_(Product.company_id == company_id, Product.id == Item.product_id))
            .outerjoin(Shipment, and_(Shipment.company_id == company_id, Shipment.warehouse_document_id == Document.id,
                                      Shipment.warehouse_document_line_id == Item.id, Shipment.product_id == Product.id))
            .outerjoin(Trade, and_(Trade.company_id == company_id, Trade.id == Shipment.trade_document_id,
                                   Trade.direction == "sale", Trade.kind == "order", Trade.currency_code == "UAH"))
            .outerjoin(Buyer, and_(Buyer.company_id == company_id, Buyer.id == Trade.counterparty_id))
            .order_by(Document.id, Item.id))


def _positions(items, rules):
    # document_accounting numbers each rule in order, then each document line by id.
    # Matching just the price would misassign equal-cost products.
    positions = {}
    number = 1
    for rule in rules:
        if rule.amount_source == "inventory_cost" and rule.side == "debit":
            for offset, row in enumerate(items):
                positions[number + offset] = (rule.account_id, row)
        number += 1 if rule.amount_source == "document_total" else len(items)
    return positions


async def _rows(db, statement, column, keys):
    result = []
    for group in batched(sorted(keys), 5000):
        result.extend((await db.execute(statement.where(column.in_(group)))).all())
    return result


async def _costs(db, company_id, lines):
    if not lines:
        return {}
    ids = {x["journal_entry_id"] for x in lines}
    links = {r.id: r for r in await _rows(db, _cost_links(company_id), Entry.id, ids)}
    documents = {r.issue_id or r.document_id for r in links.values()} - {None}
    items = defaultdict(list)
    by_id = {}
    for item in await _rows(db, _issues(company_id), Document.id, documents):
        items[item.doc].append(item)
        by_id[item.item] = item
    query = (select(Rule.accounting_rule_id, Rule.account_id, Rule.side, Rule.amount_source)
             .join(AccountingRule, AccountingRule.id == Rule.accounting_rule_id)
             .where(AccountingRule.company_id == company_id).order_by(Rule.accounting_rule_id, Rule.line_no))
    rules = defaultdict(list)
    for rule in await _rows(db, query, Rule.accounting_rule_id, {r.accounting_rule_id for r in links.values()} - {None}):
        rules[rule.accounting_rule_id].append(rule)
    positions = {doc: _positions(rows, rules[rows[0].rule]) for doc, rows in items.items()}
    keys = {}
    for line in lines:
        link = links.get(line["journal_entry_id"])
        if not link:
            continue
        amount = Decimal(line["amount"])
        expected = amount.copy_negate() if line["reversal_of_id"] else amount
        if link.issue_id:
            item = by_id.get(link.issue_line)
            if (not item or item.doc != link.issue_id or item.cost_amount is None
                    or expected != link.original_amount
                    or (link.product and link.product != item.product_id)
                    or (link.restoration and (not link.returned or link.returned != item.shipment))):
                continue
        else:
            account, item = positions.get(link.document_id, {}).get(line["line_no"], (None, None))
            if (not item or account != line["account_id"] or link.accounting_rule_id != item.rule
                    or expected != item.cost_amount):
                continue
        if item.product_id:
            keys[line["journal_line_id"]] = _Dimensions(item.product_id, item.product, item.customer_id,
                                                        item.customer, document_id=item.doc)
    return keys


def _group(lines, dimensions, dimension):
    groups, with_cost = {}, set()
    for line in lines:
        key = line["journal_line_id"]
        binding = dimensions[key]
        identifier = getattr(binding, dimension + "_id")
        group = groups.setdefault(identifier, dict(id=identifier, name=getattr(binding, dimension) or "Без прив’язки",
                                                   revenue=0, cost=0, line_ids=[]))
        group["line_ids"].append(key)
        if line["category"] == "cogs":
            with_cost.add(identifier)
            group["cost"] += _cents(line["amount"])
        else:
            group["revenue"] += _cents(line["amount"])
    for row in groups.values():
        revenue, cost = row["revenue"], row["cost"]
        gross = revenue - cost
        # A partial assignment must not turn a missing cost into a 100% margin.
        calculate = None not in groups and row["id"] in with_cost
        row.update(revenue=_money(revenue), cost=_money(cost), gross_profit=_money(gross),
                   margin_pct=_percent(gross, revenue) if calculate else None)
    return sorted(groups.values(), key=lambda row: (row["id"] is None, row["name"], row["id"]))


def _project(lines, revenue, costs):
    dimensions, sources = {}, []
    missing = 0
    for line in lines:
        key = line["journal_line_id"]
        if key in dimensions:
            raise ManagementError("Повтор рядка журналу у звіті про продажі.")
        binding = revenue.get(line["journal_entry_id"]) if line["category"] == "revenue" else costs.get(key)
        dimensions[key] = binding = binding or _Dimensions()
        if binding.product_id is None or binding.customer_id is None:
            missing += 1
        sources.append(dict(journal_line_id=key, product_id=binding.product_id, customer_id=binding.customer_id,
                            invoice_id=binding.invoice_id, document_id=binding.document_id))
    warnings = ([f"Рядків без повної прив’язки до товару та покупця — {missing}. Перевірте групу «Без прив’язки»."]
                if missing else [])
    return dict(products=_group(lines, dimensions, "product"), customers=_group(lines, dimensions, "customer"),
                sources=sources, warnings=warnings)


async def read_management_sales(db, *, company_id, lines):
    """Use only the authorized company's read_management_ledger lines, in its read transaction."""
    selected = [line for line in lines if line["category"] in {"revenue", "cogs"}]
    sales = {x["journal_entry_id"] for x in selected if x["category"] == "revenue"}
    with db.no_autoflush:
        revenue = {row[0]: _Dimensions(*row[1:]) for row in await _rows(db, _revenue(company_id), Entry.id, sales)}
        costs = await _costs(db, company_id, [x for x in selected if x["category"] == "cogs"])
        return _project(selected, revenue, costs)

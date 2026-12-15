"""Block 24.1. Multiple receipts, split dispatch, shared settlement and transaction recovery."""
from collections import Counter
from decimal import Decimal as D

import pytest
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import async_sessionmaker

from app.models.counterparty_open_item import CounterpartyOpenItem
from app.models.trade_fulfillment_line import TradeFulfillmentLine
from app.schemas.reports import Report
from app.services.reports_debt import debt_report
from app.services.reports_stock import stock_report
from app.services.trade_fulfillment_service import (
    PurchaseOrderFulfillmentRequestLine, execute_purchase_order_fulfillment,
)
from desk_fixtures import (_profit_runtime, _management_runtime, _treasury_runtime, _fx_runtime,
                           _reports_runtime, _control_runtime, _exchange_runtime, _desk_runtime, desk_db)
from phase23_trade_fixtures import lifecycle_runtime
from test_desk_trade_postgresql import base, read, send
from test_phase23_trade_postgresql import DAY, TODAY, balance, ledger, payment_balance, prepare_company
from test_profit_tax_postgresql import api

pytestmark = [pytest.mark.asyncio, pytest.mark.usefixtures("lifecycle_runtime")]


async def _document(client, url, item, party, direction, number, kind, quantity, price):
    line = dict(product_id=item["product_id"], warehouse_id=item["warehouse_id"],
                quantity=str(quantity), unit_price=price, no_vat_reason="non_vat_payer",
                tax_legal_basis="Тестові умови")
    body = dict(number=f"{number}-{kind}", kind=kind, direction=direction, counterparty_id=party,
                currency_code="UAH", document_date=DAY.isoformat(), payment_term_days=14, lines=[line])
    draft = await send(client, url + "trade-documents", body)
    endpoint = url + f"trade-documents/{draft['id']}"
    return endpoint, await send(client, endpoint + "/confirm", None, 200)


def _execution(order, number, rule, qty):
    return dict(warehouse_document_number=number, document_date=DAY.isoformat(), accounting_rule_id=rule,
                lines=[dict(trade_document_line_id=order["lines"][0]["id"], quantity=str(qty))])


async def _bill(db, client, url, item, party, direction, number, parts, price, rule):
    quantity = sum(parts)
    args = (client, url, item, party, direction, number)
    endpoint, order = await _document(*args, "order", quantity, price)
    deliveries = []
    remaining = quantity
    for i, qty in enumerate(parts):
        payload = _execution(order, f"W-{number}-{i}", rule, qty)
        if i:
            excessive = _execution(order, f"W-{number}-{i}", rule, remaining + 1)
            await send(client, endpoint + "/fulfill", excessive, 409)
            assert (await read(client, endpoint))["status"] == "partially_fulfilled"
        result = await send(client, endpoint + "/fulfill", payload, 200)
        remaining -= qty
        assert result["trade_document"]["status"] == ("partially_fulfilled" if remaining else "fulfilled")
        deliveries.append(result)
    invoice_url, invoice = await _document(*args, "invoice", quantity, price)
    for result, qty in zip(deliveries, parts, strict=True):
        line = (await db.scalars(select(TradeFulfillmentLine.id).where(
            TradeFulfillmentLine.fulfillment_id == result["fulfillment_id"]))).one()
        allocation = dict(fulfillment_id=result["fulfillment_id"], fulfillment_line_id=line,
                          invoice_line_id=invoice["lines"][0]["id"], quantity=str(qty))
        link = invoice_url + "/fulfillment-allocations"
        if len(parts) > 1:
            await send(client, link, dict(allocation, quantity=str(qty + 1)), 409)
        assert (await send(client, link, allocation, 200))["status"] == "active"
    links = (await db.execute(text("""
        select fulfillment_id, quantity, status from invoice_fulfillment_allocations
        where company_id = :company_id and invoice_id = :invoice_id order by fulfillment_id
    """), {"company_id": item["company_id"], "invoice_id": invoice["id"]})).all()
    assert links == [(row["fulfillment_id"], qty, "active") for row, qty in zip(deliveries, parts, strict=True)]
    debt = (await db.scalars(select(CounterpartyOpenItem).where(
        CounterpartyOpenItem.trade_document_id == invoice["id"]))).one()
    assert debt.original_amount == quantity * D(price) and debt.counterparty_id == party
    return debt.id, [row["warehouse_document_id"] for row in deliveries]


async def _payment(client, url, bank, party, number, direction, amount):
    payment = await send(client, url + "payments", dict(
        direction=direction, number=number, payment_date=DAY.isoformat(), currency_code="UAH",
        counterparty_id=party, bank_account_id=bank, amount=amount))
    endpoint = url + f"payments/{payment['id']}"
    await send(client, endpoint + "/confirm", None, 200)
    return endpoint


async def _apply(client, payment, debt_id, amount, code=200):
    return await send(client, payment + "/settlements", dict(open_item_id=debt_id, amount=amount), code)


async def _fifo(db, company, item, receipts, shipments):
    params = {"cid": company.id, "pid": item["product_id"], "wid": item["warehouse_id"]}
    layers = (await db.execute(text("""
        select c.issue_document_id, l.source_document_id, c.quantity, c.unit_cost
        from stock_lot_consumptions c
        join stock_lots l on l.id = c.stock_lot_id and l.company_id = c.company_id
        where c.company_id = :cid and l.product_id = :pid and l.warehouse_id = :wid
        order by c.issue_document_id, l.id"""), params)).all()
    assert layers == [(shipments[0], receipts[0], 2, D("100.01")),
                      (shipments[1], receipts[0], 1, D("100.01")),
                      (shipments[1], receipts[1], 3, D("125.02"))]
    stock = (await db.execute(text("""
        select quantity, (select sum(quantity) from stock_ledger where company_id = :cid),
               (select sum(remaining_quantity * unit_cost) from stock_lots where company_id = :cid),
               (select sum(case movement_type when 'reserve' then quantity else -quantity end)
                  from reservation_movements where company_id = :cid)
        from stock_balances where company_id = :cid and product_id = :pid and warehouse_id = :wid
    """), params)).one()
    assert stock == (1, 1, D("125.02"), 0)
    report = await stock_report(db, company.id, Report(kind="stock", start=DAY, end=DAY))
    row, = report["rows"]
    assert not report["warnings"] and row["values"]["closing"] == "1.0000"
    assert [m["value"] for m in report["metrics"]] == ["0.00", "800.11", "675.09", "125.02"]


async def _balances(db, company, expected_pairs):
    entries = await ledger(db, company)
    assert len(entries) == 2 * len(expected_pairs)
    observed = Counter()
    result = {}
    for i in range(0, len(entries), 2):
        debit, credit = entries[i:i + 2]
        assert debit[:3] == credit[:3] == (debit.id, "posted", None)
        assert debit.debit == credit.credit > 0 and debit.credit == credit.debit == 0
        observed[debit.code, credit.code, debit.debit] += 1
        result[debit.code] = result.get(debit.code, 0) + debit.debit
        result[credit.code] = result.get(credit.code, 0) - credit.credit
    assert observed == Counter((d, c, D(amount)) for d, c, amount in expected_pairs)
    return result


async def _aging(db, company, party):
    report = await debt_report(db, company.id, Report(
        kind="aging", start=DAY, end=TODAY, counterparty_id=party))
    return [row["values"]["balance"] for row in report["rows"]]


async def test_two_fifo_lots_split_delivery_and_cross_invoice_payment(desk_db):
    db = desk_db
    company, actor, parties, item, bank, rules = await prepare_company(db)
    url = base(company)
    supplier, customer = parties["purchase"], parties["sale"]
    async with api(db, company, actor) as client:
        buy = db, client, url, item, supplier, "purchase"
        first, a = await _bill(*buy, "A", [3], "100.01", rules["purchase"])
        second, b = await _bill(*buy, "B", [4], "125.02", rules["purchase"])
        sale, issues = await _bill(db, client, url, item, customer, "sale", "S", [2, 4], "170.05", rules["sale"])
        await _fifo(db, company, item, a + b, issues)
        debts = url + "counterparty-open-items/"
        outgoing = await _payment(client, url, bank, supplier, "A+B", "outgoing", "450.03")
        await _apply(client, outgoing, sale, "1.00", 422)
        await _apply(client, outgoing, first, "300.04", 409)
        await payment_balance(client, outgoing, D("450.03"), 0)
        await _apply(client, outgoing, first, "300.03")
        await _apply(client, outgoing, second, "150.01", 409)
        await payment_balance(client, outgoing, D("450.03"), D("300.03"))
        await _apply(client, outgoing, second, "150.00")
        await payment_balance(client, outgoing, D("450.03"), D("450.03"))
        await balance(client, debts + str(first), D("300.03"), D("300.03"), "settled")
        await balance(client, debts + str(second), D("500.08"), D("150.00"), "partially_settled")
        incoming = await _payment(client, url, bank, customer, "S-1", "incoming", "510.15")
        await _apply(client, incoming, sale, "510.15")
        await balance(client, debts + str(sale), D("1020.30"), D("510.15"), "partially_settled")
        assert await _aging(db, company, supplier) == ["350.08"]
        assert await _aging(db, company, customer) == ["510.15"]
        # Customer advances are cleared against each delivery's recognized revenue.
        partial = [("281", "631", "300.03"), ("281", "631", "500.08"),
                   ("902", "281", "200.02"), ("902", "281", "475.07"),
                   ("361", "702", "340.10"), ("361", "702", "680.20"),
                   ("371", "311", "450.03"), ("631", "371", "300.03"), ("631", "371", "150.00"),
                   ("311", "681", "510.15"), ("681", "361", "340.10"), ("681", "361", "170.05")]
        assert await _balances(db, company, partial) == {
            "281": D("125.02"), "902": D("675.09"), "702": D("-1020.30"),
            "631": D("-350.08"), "361": D("510.15"), "311": D("60.12"), "371": 0, "681": 0}
        final_buy = await _payment(client, url, bank, supplier, "B-2", "outgoing", "350.08")
        await _apply(client, final_buy, second, "350.08")
        final_sale = await _payment(client, url, bank, customer, "S-2", "incoming", "510.15")
        await _apply(client, final_sale, sale, "510.15")
        await balance(client, debts + str(second), D("500.08"), D("500.08"), "settled")
        await balance(client, debts + str(sale), D("1020.30"), D("1020.30"), "settled")
        posted = (await db.execute(text("""
            select open_item_id, amount, status from payment_settlement_allocations
            where company_id = :cid order by id"""), {"cid": company.id})).all()
        assert posted == [(first, D("300.03"), "active"), (second, D("150.00"), "active"),
                          (sale, D("510.15"), "active"), (second, D("350.08"), "active"),
                          (sale, D("510.15"), "active")]
        assert await _aging(db, company, supplier) == await _aging(db, company, customer) == []
        final = partial + [("371", "311", "350.08"), ("631", "371", "350.08"),
                           ("311", "681", "510.15"), ("681", "361", "510.15")]
        assert await _balances(db, company, final) == {
            "281": D("125.02"), "902": D("675.09"), "702": D("-1020.30"),
            "631": 0, "361": 0, "311": D("220.19"), "371": 0, "681": 0}
        await _fifo(db, company, item, a + b, issues)


async def _receipt_footprint(db, company_id):
    snapshot = text("""
        select (select count(*) from documents where company_id = :cid),
               (select count(*) from trade_fulfillments where company_id = :cid),
               (select count(*) from trade_fulfillment_lines where company_id = :cid),
               (select count(*) from stock_lots where company_id = :cid),
               (select count(*) from stock_ledger where company_id = :cid),
               (select count(*) from stock_balances where company_id = :cid),
               (select count(*) from journal_entries where company_id = :cid),
               (select count(*) from counterparty_open_items where company_id = :cid)
    """)
    return (await db.execute(snapshot, {"cid": company_id})).one()


async def test_receipt_rollback_after_posting_leaves_retryable_order(desk_db):
    """Rollback after inventory and journal writes, then retry with the same document number."""
    db = desk_db
    company, actor, parties, item, _, rules = await prepare_company(db)
    async with api(db, company, actor) as client:
        endpoint, order = await _document(client, base(company), item, parties["purchase"],
                                          "purchase", "R", "order", 2, "50.01")
        clean = (0,) * 8
        posted = (1, 1, 1, 1, 1, 1, 1, 0)
        assert await _receipt_footprint(db, company.id) == clean
        factory = async_sessionmaker(db.bind, expire_on_commit=False)
        async with factory() as transaction:
            result = await execute_purchase_order_fulfillment(
                transaction, company_id=company.id, trade_document_id=order["id"],
                warehouse_document_number="W-R", document_date=DAY, accounting_rule_id=rules["purchase"],
                created_by=actor.id, request_lines=[PurchaseOrderFulfillmentRequestLine(
                    trade_document_line_id=order["lines"][0]["id"], quantity=D("2"))])
            assert result.journal_entry.status == "posted"
            assert await _receipt_footprint(transaction, company.id) == posted
            assert await _receipt_footprint(db, company.id) == clean
            await transaction.rollback()
        assert await _receipt_footprint(db, company.id) == clean
        assert (await read(client, endpoint))["status"] == "confirmed"
        payload = _execution(order, "W-R", rules["purchase"], 2)
        accepted = await send(client, endpoint + "/fulfill", payload, 200)
        assert accepted["trade_document"]["status"] == "fulfilled"
        await send(client, endpoint + "/fulfill", payload, 409)
        assert await _receipt_footprint(db, company.id) == posted
        assert await _balances(db, company, [("281", "631", "100.02")]) == {"281": D("100.02"), "631": D("-100.02")}

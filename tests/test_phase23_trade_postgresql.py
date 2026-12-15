"""From linked orders to physical stock, open items, actual payments and the general ledger."""
from datetime import date, datetime, timezone
from decimal import Decimal as D
from zoneinfo import ZoneInfo

import pytest
from sqlalchemy import select, text

from app.models.account import Account
from app.models.accounting_rule import AccountingRule
from app.models.accounting_rule_line import AccountingRuleLine
from app.models.bank_account import BankAccount
from app.models.counterparty import Counterparty
from app.models.counterparty_open_item import CounterpartyOpenItem
from app.models.trade_fulfillment_line import TradeFulfillmentLine
from app.services.company_chart_of_accounts_seeding_service import seed_company_chart_of_accounts
from app.services.company_default_accounting_rules_service import seed_company_default_accounting_rules
from app.services.company_vat_policy_service import append_vat_policy, append_counterparty_vat_registration
from desk_fixtures import (_profit_runtime, _management_runtime, _treasury_runtime, _fx_runtime,
                           _reports_runtime, _control_runtime, _exchange_runtime, _desk_runtime, desk_db)
from phase23_trade_fixtures import lifecycle_runtime
from test_desk_trade_postgresql import base, read, send
from test_profit_tax_ledger_postgresql import _open_month, seed_profit_company
from test_profit_tax_postgresql import api, rights
from test_reports_stock_postgresql import _save, _item

pytestmark = [pytest.mark.asyncio, pytest.mark.usefixtures("lifecycle_runtime")]
DAY = min(date(2026, 11, 12), datetime.now(timezone.utc).date())
TODAY = datetime.now(ZoneInfo("Europe/Kyiv")).date()
GRANTS = set("""trade_documents.create trade_documents.read trade_documents.confirm trade_documents.fulfill
trade_documents.cancel trade_documents.fulfillments.reverse trade_documents.allocations.read
trade_documents.allocations.manage payments.read payments.manage payments.settlements.manage
payments.settlements.read counterparties.read counterparty_open_items.read""".split())


async def prepare_company(db):
    c, actor = await seed_profit_company(db)
    await rights(db, c, actor, GRANTS)
    await _open_month(db, c.id, DAY)
    await _open_month(db, c.id, TODAY)
    await _open_month(db, c.id, datetime.now(timezone.utc).date())
    await seed_company_chart_of_accounts(session=db, company_id=c.id)
    issue, = await seed_company_default_accounting_rules(session=db, company_id=c.id)
    ac = dict((await db.execute(select(Account.code, Account.id).where(Account.company_id == c.id))).all())
    receipt = await _save(db, AccountingRule(
        company_id=c.id, code="R-23", name="Надходження запасів", document_type="receipt",
        lines=[AccountingRuleLine(line_no=1, account_id=ac["281"], side="debit", amount_source="document_total"),
               AccountingRuleLine(line_no=2, account_id=ac["631"], side="credit", amount_source="document_total")]))
    bank = await _save(db, BankAccount(company_id=c.id, accounting_account_id=ac["311"],
                                      name="Тестовий рахунок", account_number="T-23", currency_code="UAH"))
    policy = dict(effective_from=DAY, payer_status="non_vat_payer", legal_basis="Тестові умови")
    await append_vat_policy(db, company_id=c.id, data=policy, created_by=actor.id)
    parties = {}
    for direction, kind in [("purchase", "supplier"), ("sale", "customer")]:
        p = await _save(db, Counterparty(company_id=c.id, name=kind, counterparty_type=kind))
        await append_counterparty_vat_registration(
            db, company_id=c.id, counterparty_id=p.id, data=policy, created_by=actor.id)
        parties[direction] = p.id
    item = await _item(db, c)
    await db.commit()
    return c, actor, parties, item, bank.id, {"purchase": receipt.id, "sale": issue.id}


async def warehouse_entry(db, item, result, direction):
    """Match the API response to the persisted warehouse, FIFO and accounting records."""
    query = text("""
        select d.document_type, d.status, s.quantity, j.status, i.valuation_method, i.cost_amount
        from documents d
        join stock_ledger s on s.document_id = d.id and s.company_id = d.company_id
        join journal_entries j on j.document_id = d.id and j.company_id = d.company_id
        left join inventory_cost_entries i on i.document_id = d.id and i.document_line_id = s.document_line_id
        where d.company_id = :company_id and d.id = :document and j.id = :entry
          and s.product_id = :product_id and s.warehouse_id = :warehouse_id
    """)
    params = dict(item, document=result["warehouse_document_id"], entry=result["journal_entry_id"])
    posting = (await db.execute(query, params)).one()
    if direction == "purchase":
        assert posting[:4] == ("receipt", "posted", 5, "posted")
    else:
        assert posting == ("issue", "posted", -3, "posted", "fifo", D("300.03"))


async def flow(db, client, url, direction, party, item, bank, rule, *, split=False):
    quantity, price = ("5", "100.01") if direction == "purchase" else ("3", "170.05")
    total = D(quantity) * D(price)
    line = dict(product_id=item["product_id"], warehouse_id=item["warehouse_id"], quantity=quantity, unit_price=price,
                no_vat_reason="non_vat_payer", tax_legal_basis="Тестові умови")
    trade = url + "trade-documents/"

    async def confirm(kind):
        body = dict(number=direction + "-" + kind, kind=kind, direction=direction, counterparty_id=party,
                    currency_code="UAH", document_date=DAY.isoformat(), payment_term_days=14, lines=[line])
        draft = await send(client, trade[:-1], body)
        doc = await send(client, trade + str(draft["id"]) + "/confirm", None, 200)
        assert doc["status"] == "confirmed"
        return doc

    order = await confirm("order")
    fulfillment = dict(warehouse_document_number="W-" + direction, document_date=DAY.isoformat(),
                       accounting_rule_id=rule, lines=[dict(trade_document_line_id=order["lines"][0]["id"], quantity=quantity)])
    order_url = trade + str(order["id"])
    result = await send(client, order_url + "/fulfill", fulfillment, 200)
    await send(client, order_url + "/fulfill", fulfillment, 409)
    assert result["trade_document"]["status"] == "fulfilled"
    await warehouse_entry(db, item, result, direction)

    invoice = await confirm("invoice")
    invoice_url = trade + str(invoice["id"])
    fulfillment_line = await db.scalar(select(TradeFulfillmentLine.id).where(
        TradeFulfillmentLine.fulfillment_id == result["fulfillment_id"]))
    match = dict(fulfillment_id=result["fulfillment_id"], fulfillment_line_id=fulfillment_line,
                 invoice_line_id=invoice["lines"][0]["id"], quantity=quantity)
    linked = await send(client, invoice_url + "/fulfillment-allocations", match, 200)
    assert linked["status"] == "active"
    debt = await db.scalar(select(CounterpartyOpenItem).where(CounterpartyOpenItem.trade_document_id == invoice["id"]))
    assert debt.original_amount == total and debt.status == "open"
    open_url = url + "counterparty-open-items/" + str(debt.id)
    assert debt.item_type == ("payable" if direction == "purchase" else "receivable")
    await balance(client, open_url, total, D("0"), "open")
    allocations = []
    amounts = [D("100.00"), total - 100] if split else [total]
    for index, amount in enumerate(amounts):
        pay = dict(direction="outgoing" if direction == "purchase" else "incoming",
                   number=f"P-{direction}-{index}", payment_date=DAY.isoformat(),
                   currency_code="UAH", counterparty_id=party, bank_account_id=bank, amount=str(amount))
        draft = await send(client, url + "payments", pay)
        endpoint = url + "payments/" + str(draft["id"])
        await send(client, endpoint + "/confirm", None, 200)
        await send(client, endpoint + "/confirm", None, 409)
        await payment_balance(client, endpoint, amount, 0)
        await send(client, endpoint + "/settlements",
                   dict(open_item_id=debt.id, amount=str(amount + D("0.01"))), 409)
        details = dict(open_item_id=debt.id, amount=str(amount))
        settled = await send(client, endpoint + "/settlements", details, 200)
        assert settled["status"] == "active"
        allocations.append((endpoint, settled["id"], amount))
        await send(client, endpoint + "/settlements", details, 409)
        await send(client, endpoint + "/cancel", None, 409)
        await send(client, invoice_url + "/cancel", None, 409)
        await payment_balance(client, endpoint, amount, amount)
        await balance(client, open_url, total, sum(amounts[:index + 1]),
                      "settled" if index == len(amounts) - 1 else "partially_settled")
    return dict(order=order_url, invoice=invoice_url, open_item=open_url,
                total=total, allocations=allocations, linked=linked["id"], fulfillment=result["fulfillment_id"])


async def balance(client, open_url, total, settled, status):
    item = await read(client, open_url)
    assert item["status"] == status
    assert D(item["settled_amount"]) == settled
    assert D(item["open_amount"]) == total - settled


async def payment_balance(client, endpoint, total, settled):
    pay = await read(client, endpoint)
    assert D(pay["settled_amount"]) == settled
    assert D(pay["unallocated_amount"]) == total - settled


async def unwind(client, doc):
    invoice, order = doc["invoice"], doc["order"]
    settled = doc["total"]
    for payment, allocation, amount in reversed(doc["allocations"]):
        rev = payment + f"/settlements/{allocation}/reverse"
        assert (await send(client, rev, None, 200))["status"] == "reversed"
        await send(client, rev, None, 409)
        settled -= amount
        await balance(client, doc["open_item"], doc["total"], settled, "partially_settled" if settled else "open")
        await payment_balance(client, payment, amount, 0)
        assert (await send(client, payment + "/cancel", None, 200))["status"] == "cancelled"
    reverse = order + f"/fulfillments/{doc['fulfillment']}/reverse"
    reversal = dict(reversal_date=TODAY.isoformat())
    await send(client, reverse, reversal, 409)
    unlink = invoice + f"/fulfillment-allocations/{doc['linked']}/reverse"
    assert (await send(client, unlink, None, 200))["status"] == "reversed"
    assert (await send(client, invoice + "/cancel", None, 200))["status"] == "cancelled"
    item = await read(client, doc["open_item"])
    assert item["status"] == "cancelled" and D(item["open_amount"]) == 0
    await send(client, reverse, reversal, 200)
    await send(client, reverse, reversal, 409)
    assert (await send(client, order + "/cancel", None, 200))["status"] == "cancelled"


async def stock(db, item, quantity):
    q = await db.execute(text("""
        select coalesce((select sum(quantity) from stock_ledger where company_id = :company_id and
                product_id = :product_id and warehouse_id = :warehouse_id), 0),
               coalesce((select sum(quantity) from stock_balances where company_id = :company_id and
                product_id = :product_id and warehouse_id = :warehouse_id), 0),
               coalesce((select sum(remaining_quantity * unit_cost) from stock_lots where company_id = :company_id and
                product_id = :product_id and warehouse_id = :warehouse_id), 0),
               coalesce((select sum(case movement_type when 'reserve' then quantity else -quantity end)
                from reservation_movements where company_id = :company_id and
                product_id = :product_id and warehouse_id = :warehouse_id), 0)"""), item)
    assert q.one() == (quantity, quantity, quantity * D("100.01"), 0)


async def ledger(db, c):
    query = text("""
        select j.id, j.status, j.reversal_of_id, a.code, l.debit, l.credit
        from journal_entries j
        join journal_entry_lines l on l.journal_entry_id = j.id
        join accounts a on a.id = l.account_id and a.company_id = j.company_id
        where j.company_id = :cid order by j.id, l.line_no
    """)
    return (await db.execute(query, dict(cid=c.id))).all()


async def check_ledger(db, c, split, reversed_all):
    expected = [("281", "631", "500.05")]
    for amount in (["100.00", "400.05"] if split else ["500.05"]):
        expected.extend([("371", "311", amount), ("631", "371", amount)])
    expected.extend([("902", "281", "300.03"), ("361", "702", "510.15")])
    for amount in (["100.00", "410.15"] if split else ["510.15"]):
        expected.extend([("311", "681", amount), ("681", "361", amount)])
    rows = await ledger(db, c)
    assert len(rows) == len(expected) * (4 if reversed_all else 2)
    originals = {}
    for pos, (debit, credit, amount) in enumerate(expected):
        left, right = rows[2 * pos:2 * pos + 2]
        status = "reversed" if reversed_all else "posted"
        assert left[:3] == right[:3] == (left.id, status, None)
        assert left[3:] == (debit, D(amount), 0)
        assert right[3:] == (credit, 0, D(amount))
        originals[left.id] = (debit, credit, D(amount))
    assert len(originals) == len(expected)
    if reversed_all:
        for i in range(len(expected) * 2, len(rows), 2):
            left, right = rows[i:i + 2]
            assert left[:3] == right[:3] == (left.id, "posted", left.reversal_of_id)
            debit, credit, amount = originals.pop(left.reversal_of_id)
            assert left[3:] == (debit, 0, amount)
            assert right[3:] == (credit, amount, 0)
        assert not originals


@pytest.mark.parametrize("split", [False, True])
async def test_purchase_through_sale_and_full_reversal(desk_db, split):
    db = desk_db
    c, actor, parties, item, bank, rules = await prepare_company(db)
    async with api(db, c, actor) as client:
        buy = await flow(db, client, base(c), "purchase", parties["purchase"], item, bank, rules["purchase"], split=split)
        await stock(db, item, 5)
        sale = await flow(db, client, base(c), "sale", parties["sale"], item, bank, rules["sale"], split=split)
        await stock(db, item, 2)
        await check_ledger(db, c, split, False)
        await unwind(client, sale)
        await stock(db, item, 5)
        await unwind(client, buy)
        await stock(db, item, 0)
        await check_ledger(db, c, split, True)


async def test_no_reservation_or_debt_on_forbidden_or_unstocked_sale(desk_db):
    db = desk_db
    company, actor, parties, item, _, _ = await prepare_company(db)
    _, outsider = await seed_profit_company(db)
    await db.commit()
    create_url = base(company) + "trade-documents"
    line = dict(product_id=item["product_id"], warehouse_id=item["warehouse_id"],
                quantity="1", unit_price="10.00", no_vat_reason="non_vat_payer",
                tax_legal_basis="Тестові умови")
    body = dict(number="NO-STOCK", kind="order", direction="sale", counterparty_id=parties["sale"],
                currency_code="UAH", document_date=DAY.isoformat(), payment_term_days=14, lines=[line])
    async with api(db, company, actor) as client:
        order = await send(client, create_url, body)
    order_url = create_url + "/" + str(order["id"])
    async with api(db, company, outsider) as client:
        await send(client, order_url + "/confirm", None, 403)
    async with api(db, company, actor) as client:
        error = await send(client, order_url + "/confirm", None, 409)
        assert "Insufficient available stock" in error["detail"]
        assert (await read(client, order_url))["status"] == "draft"
    await stock(db, item, 0)
    assert not await ledger(db, company)
    assert not await db.scalar(select(CounterpartyOpenItem.id).where(
        CounterpartyOpenItem.company_id == company.id))

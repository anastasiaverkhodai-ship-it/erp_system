"""24.2. Payment source -> output VAT event -> ledger -> monthly draft and XML."""
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal as D
from hashlib import sha256
from xml.etree import ElementTree as ET

import pytest
from fastapi import HTTPException
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.company_vat_policy import CompanyVatPolicy
from app.models.counterparty import Counterparty
from app.models.counterparty_open_item import CounterpartyOpenItem
from app.models.counterparty_vat_registration import CounterpartyVatRegistration
from app.models.payment import Payment
from app.models.payment_settlement_allocation import PaymentSettlementAllocation
from app.models.product import Product
from app.models.tax_calculation import TaxCalculation
from app.models.trade_document import TradeDocument
from app.models.trade_document_line import TradeDocumentLine
from app.models.vat_declaration_source_line import VatDeclarationSourceLine
from app.models.warehouse import Warehouse
from app.services.company_chart_of_accounts_seeding_service import seed_company_chart_of_accounts
from app.services.output_vat_gl_reconciliation_service import reconcile_output_vat_gl
from app.services.tax_recognition_lifecycle_service import reconcile_output_tax_for_invoice
from app.services.vat_declaration_export_persistence_service import create_or_get_vat_declaration_export as export
from app.services.vat_declaration_orchestration_service import build_vat_declaration_idempotent as build
from app.services.vat_register_service import get_vat_register
from app.services.vat_declaration_lifecycle_service import append_vat_declaration_status as transition
from phase23_vat_fixtures import export_runtime
from phase24_vat_fixtures import recognition_runtime
from profit_tax_fixtures import profit_db, _profit_runtime
from test_profit_tax_ledger_postgresql import seed_profit_company, _open_month

pytestmark = pytest.mark.asyncio
START, PAYMENT, END = (date(2026, 9, day) for day in (1, 3, 30))


async def save(db, obj):
    db.add(obj)
    await db.flush()
    return obj


async def seed(db):
    company, actor = await seed_profit_company(db)
    cid, uid = company.id, actor.id
    company.edrpou, company.vat_number = f"{73000000+cid:08}", f"{730000000000+cid:012}"
    await _open_month(db, cid, START)
    await seed_company_chart_of_accounts(session=db, company_id=cid)
    party = await save(db, Counterparty(company_id=cid, name="Клієнт", counterparty_type="both"))
    product = await save(db, Product(company_id=cid, name="Товар", sku="VAT-24"))
    store = await save(db, Warehouse(company_id=cid, name="Склад"))
    common = dict(company_id=cid, created_by=uid)
    status = dict(**common, effective_from=START, payer_status="vat_payer", legal_basis="Синтетичний приклад")
    policy = await save(db, CompanyVatPolicy(**status, vat_number=company.vat_number))
    reg = await save(db, CounterpartyVatRegistration(**status, counterparty_id=party.id, vat_number="888888880001"))
    doc = await save(db, TradeDocument(**common, counterparty_id=party.id, number="INV-24", direction="sale",
        kind="invoice", status="confirmed", document_date=START, vat_policy_id=policy.id,
        counterparty_vat_registration_id=reg.id))
    line = await save(db, TradeDocumentLine(company_id=cid, trade_document_id=doc.id, line_number=1,
        product_id=product.id, warehouse_id=store.id, quantity=D(10), unit_price=D(10), tax_rate_code="VAT20",
        tax_recognition_method="first_event", tax_price_mode="exclusive"))
    calc = await save(db, TaxCalculation(company_id=cid, trade_document_id=doc.id, trade_document_line_id=line.id,
        product_id=product.id, tax_type="vat", direction="output", tax_rate_code="VAT20", tax_rate=D(".20"),
        treatment="taxable", recognition_method="first_event", taxable_base=D(100), tax_amount=D(20),
        currency_code="UAH", calculation_date=START))
    item = await save(db, CounterpartyOpenItem(company_id=cid, trade_document_id=doc.id, counterparty_id=party.id,
        item_type="receivable", status="open", document_date=START, due_date=END, currency_code="UAH",
        original_amount=D(120)))
    payment = await save(db, Payment(**common, counterparty_id=party.id, number="P-24", direction="incoming",
        status="confirmed", confirmed_at=datetime(2026, 9, 3, tzinfo=timezone.utc), payment_date=PAYMENT,
        currency_code="UAH", amount=D(72)))
    alloc = PaymentSettlementAllocation(**common, payment_id=payment.id, open_item_id=item.id, amount=D(72))
    return common, doc.id, calc.id, alloc


async def recognize(db, args, invoice, day):
    result, = await reconcile_output_tax_for_invoice(db, **args, invoice_id=invoice, adjustment_date=day)
    return result.created_events


async def test_partial_advance_gl_and_monthly_snapshot(profit_db):
    db = profit_db
    args, invoice, calc, alloc = await seed(db)
    cid = args["company_id"]
    assert await recognize(db, args, invoice, START) == ()
    await save(db, alloc)
    event, = await recognize(db, args, invoice, PAYMENT)
    assert event.tax_calculation_id == calc and event.payment_settlement_allocation_id == alloc.id
    assert event.recognition_date == PAYMENT
    assert event.recognized_taxable_base == 60 and event.recognized_tax_amount == 12
    await db.commit()
    async with AsyncSession(db.bind, expire_on_commit=False) as fresh:
        assert await recognize(fresh, args, invoice, PAYMENT) == ()
        check = await reconcile_output_vat_gl(fresh, company_id=cid, date_from=START, date_to=END)
        assert check.matched and check.posted_output_vat == check.expected_output_vat == 12
        source = dict(**args, reporting_year=2026, reporting_month=9, idempotency_key="sep24",
                      source_cutoff_at=datetime.now(timezone.utc))
        draft = await build(fresh, **source)
        assert draft.output_taxable_base == 60 and draft.output_vat == draft.vat_payable == 12
        record = await export(fresh, **args, vat_declaration_id=draft.id)
        await fresh.commit()

    async with AsyncSession(db.bind, expire_on_commit=False) as fresh:
        assert (await build(fresh, **source)).id == draft.id
        report = await get_vat_register(fresh, company_id=cid, date_from=START, date_to=END,
                                        as_of=draft.source_cutoff_at, declaration_id=draft.id)
        assert report["declaration"] == {"id": draft.id, "checked": True}
        assert report["totals"]["output"] == dict(taxable_base=60, expected_vat=12, posted_vat=12, difference=0)
        assert [issue["code"] for issue in report["issues"]] == ["missing_tax_document"]
        row, = (await fresh.scalars(select(VatDeclarationSourceLine).where(
            VatDeclarationSourceLine.company_id == cid,
            VatDeclarationSourceLine.vat_declaration_id == draft.id))).all()
        assert row.source_kind == "output_tax_recognition" and row.tax_recognition_event_id == event.id
        assert (row.economic_effective_date, row.taxable_base_delta, row.tax_amount_delta) == (PAYMENT, 60, 12)
        assert await postings(fresh, cid) == [
            (event.id, PAYMENT, "posted", "641", 0, 12), (event.id, PAYMENT, "posted", "643", 12, 0),
        ]
        again = await export(fresh, **args, vat_declaration_id=draft.id)
        assert again.id == record.id and sha256(again.payload).hexdigest() == record.payload_sha256
        xml = ET.fromstring(again.payload)
        assert xml.findtext("HEADER/DECLARATION_ID") == str(draft.id)
        assert xml.findtext("HEADER/REPORTING_MONTH") == "9"
        assert [D(xml.findtext("BODY/" + field)) for field in
                ("OUTPUT_TAXABLE_BASE", "OUTPUT_VAT", "INPUT_VAT_CREDIT", "VAT_PAYABLE")] == [60, 12, 0, 12]
        with pytest.raises(HTTPException, match="missing_tax_document") as blocked:
            await transition(db=fresh, **args, vat_declaration_id=draft.id, new_status="finalized",
                             event_date=date.today())
        assert blocked.value.status_code == 409
        with pytest.raises(HTTPException, match="already used|different|reused|reuse"):
            async with fresh.begin_nested():
                await build(fresh, **dict(source, source_cutoff_at=source["source_cutoff_at"] - timedelta(seconds=1)))


async def postings(db, cid):
    result = await db.execute(text("""
        SELECT j.tax_recognition_event_id, j.entry_date, j.status, a.code, l.debit, l.credit
        FROM journal_entries j JOIN journal_entry_lines l ON l.journal_entry_id = j.id
        JOIN accounts a ON a.id = l.account_id AND a.company_id = j.company_id
        WHERE j.company_id = :cid ORDER BY j.id, a.code
    """), {"cid": cid})
    return result.all()


async def test_closed_period_then_release_and_reverse(profit_db):
    db = profit_db
    args, invoice, calc, alloc = await seed(db)
    cid = args["company_id"]
    await save(db, alloc)
    await db.commit()
    with pytest.raises(HTTPException, match="closed"):
        async with db.begin_nested():
            await db.execute(text("""
                UPDATE accounting_periods SET status='closed', is_locked=true
                WHERE company_id=:cid AND year=2026 AND month=9
            """), {"cid": cid})
            await recognize(db, args, invoice, PAYMENT)
    assert not await postings(db, cid)
    assert await db.scalar(text("select count(*) from tax_recognition_events where company_id=:cid"),
                           {"cid": cid}) == 0
    original, = await recognize(db, args, invoice, PAYMENT)
    await db.commit()
    # Synthetic removal of the application of the advance to the invoice, not a bank refund.
    alloc.status = "reversed"
    alloc.reversed_by = args["created_by"]
    alloc.reversed_at = datetime(2026, 9, 4, tzinfo=timezone.utc)
    await db.flush()
    day = date(2026, 9, 4)
    undo, = await recognize(db, args, invoice, day)
    assert undo.reversal_of_id == original.id and undo.tax_calculation_id == calc
    await db.commit()
    async with AsyncSession(db.bind, expire_on_commit=False) as fresh:
        assert await recognize(fresh, args, invoice, day) == ()
        assert await postings(fresh, cid) == [
            (original.id, PAYMENT, "reversed", "641", 0, 12), (original.id, PAYMENT, "reversed", "643", 12, 0),
            (undo.id, day, "posted", "641", 12, 0), (undo.id, day, "posted", "643", 0, 12),
        ]
        for end, expected in ((PAYMENT, 12), (END, 0)):
            control = await reconcile_output_vat_gl(fresh, company_id=cid, date_from=START, date_to=end)
            assert control.matched and control.expected_output_vat == control.posted_output_vat == expected
        snapshot = await build(fresh, **args, reporting_year=2026, reporting_month=9, idempotency_key="after-reversal",
                               source_cutoff_at=datetime.now(timezone.utc))
        assert snapshot.output_taxable_base == snapshot.output_vat == snapshot.vat_payable == 0
        lines = (await fresh.execute(select(
            VatDeclarationSourceLine.tax_recognition_event_id, VatDeclarationSourceLine.taxable_base_delta,
            VatDeclarationSourceLine.tax_amount_delta, VatDeclarationSourceLine.source_reversal_of_id,
        ).where(VatDeclarationSourceLine.vat_declaration_id == snapshot.id)
         .order_by(VatDeclarationSourceLine.line_number))).all()
        assert lines == [(original.id, 60, 12, None), (undo.id, -60, -12, original.id)]
        await fresh.commit()

    # A zero net draft does not resolve the missing invoice and correction.
    async with AsyncSession(db.bind, expire_on_commit=False) as fresh:
        control = await get_vat_register(
            fresh, company_id=cid, date_from=START, date_to=END,
            as_of=snapshot.source_cutoff_at, declaration_id=snapshot.id,
        )
        assert control["declaration"] == {"id": snapshot.id, "checked": True}
        assert sorted((issue["code"], issue["source_id"]) for issue in control["issues"]) == [
            ("missing_tax_document", original.id), ("missing_tax_document", undo.id),
        ]
        with pytest.raises(HTTPException, match="missing_tax_document") as blocked:
            await transition(db=fresh, **args, vat_declaration_id=snapshot.id, new_status="finalized",
                             event_date=date.today())
        assert blocked.value.status_code == 409

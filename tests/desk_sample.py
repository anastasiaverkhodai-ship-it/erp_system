"""Synthetic dashboard data for the private Chromium/PostgreSQL test only."""
from datetime import date
from decimal import Decimal
import os

from sqlalchemy import func, select
from sqlalchemy.engine import make_url

from app.models.account import Account
from app.models.bank_account import BankAccount
from app.models.counterparty import Counterparty
from app.models.journal_entry import JournalEntry
from app.models.payment import Payment
from app.services.payment_lifecycle_service import cancel_payment, confirm_payment, create_payment_draft
from app.services.payment_types import PaymentDirection
from test_profit_tax_ledger_postgresql import _open_month
from tests.hr.payroll_migrated_evidence_fixtures import require_private_socket


# Day in November 2026, partner (first two are customers), UAH, purpose.
OPERATIONS = (
    (2, 0, "42500.00", "Аванс за меблі"),
    (3, 2, "14730.25", "Закупівля деревини"),
    (5, 1, "21980.00", "Оплата рахунку № 45"),
    (6, 3, "9150.00", "Доставка замовлень"),
    (9, 0, "38700.00", "Оплата за договором № 12"),
    (10, 2, "28490.00", "Матеріали для цеху"),
    (12, 3, "5690.50", "Перевезення матеріалів"),
    (13, 1, "65380.75", "Оплата партії столів"),
    (16, 2, "33210.00", "Передоплата за матеріали"),
    (18, 0, "27490.00", "Оплата рахунку № 54"),
    (20, 1, "18410.50", "Передоплата за шафи"),
    (23, 3, "12650.00", "Послуги з доставки"),
    (26, 2, "21400.00", "Оплата рахунку № 89"),
    (27, 0, "51850.00", "Оплата замовлення № 62"),
)


async def seed_money(db, company, actor):
    """The caller commits after seeding. Both inactive examples start as real drafts."""
    require_private_socket(db.bind.url, make_url(os.environ["ERP_TEST_OBSERVER_DATABASE_URL"]))
    cid = company.id
    await _open_month(db, cid, date(2026, 11, 1))
    accounts = {
        code: Account(company_id=cid, code=code, name=name, is_system=True,
                      account_type="liability" if code == "681" else "asset",
                      normal_balance="credit" if code == "681" else "debit")
        for code, name in (("371", "Розрахунки за виданими авансами"),
                           ("681", "Розрахунки за авансами одержаними"),
                           ("311", "Поточні рахунки в національній валюті"))
    }
    db.add_all(accounts.values())
    await db.flush()
    bank = BankAccount(company_id=cid, accounting_account_id=accounts["311"].id,
                       name="Поточний рахунок", account_number="TEST-22-UAH", currency_code="UAH")
    partners = [Counterparty(company_id=cid, name=name, counterparty_type="both")
                for name in ("ТОВ «Теплий дім»", "ТОВ «Простір»", "ТОВ «Явір»", "ПП «Вектор Транс»")]
    db.add_all([bank, *partners])
    await db.flush()

    async def draft(number, day, partner, amount, description):
        return await create_payment_draft(
            db, company_id=cid, counterparty_id=partners[partner].id, bank_account_id=bank.id,
            number=f"ПЛ-{number:04d}", contract_id=None, payment_date=date(2026, 11, day),
            direction=PaymentDirection.INCOMING if partner < 2 else PaymentDirection.OUTGOING,
            currency_code="UAH", amount=Decimal(amount), created_by=actor.id, description=description,
        )

    for number, operation in enumerate(OPERATIONS, start=201):
        row = await draft(number, *operation)
        await confirm_payment(db, company_id=cid, payment_id=row.id, confirmed_by=actor.id)
    cancelled = await draft(215, 28, 1, "15700.00", "Аванс за зміненим замовленням")
    await cancel_payment(db, company_id=cid, payment_id=cancelled.id, cancelled_by=actor.id)
    await draft(216, 30, 2, "8600.00", "Рахунок за фурнітуру")
    await db.flush()
    scope = (Payment.company_id == cid, Payment.payment_date.between(date(2026, 11, 1), date(2026, 11, 30)),
             Payment.currency_code == "UAH")
    counts = dict((await db.execute(select(Payment.status, func.count()).where(*scope)
                                    .group_by(Payment.status))).all())
    assert counts == {"confirmed": len(OPERATIONS), "draft": 1, "cancelled": 1}
    totals = dict((await db.execute(select(Payment.direction, func.sum(Payment.amount))
                                    .where(*scope, Payment.status == "confirmed")
                                    .group_by(Payment.direction))).all())
    posted = await db.scalar(select(func.count()).select_from(JournalEntry).where(
        JournalEntry.company_id == cid, JournalEntry.payment_id.is_not(None), JournalEntry.status == "posted"))
    assert posted == len(OPERATIONS)
    for incoming, direction in ((True, "incoming"), (False, "outgoing")):
        assert totals[direction] == sum(Decimal(value) for _, p, value, _ in OPERATIONS if (p < 2) == incoming)
    return totals["incoming"], totals["outgoing"]

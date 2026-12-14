"""Real JWT, repeatable reads, lifecycle operations and database gates on a disposable cluster."""
import asyncio
from datetime import datetime, timedelta
from decimal import Decimal
from pathlib import Path
from uuid import uuid4

import pytest
from sqlalchemy import select, text
from sqlalchemy.exc import DBAPIError

from control_fixtures import (_profit_runtime, _management_runtime, _treasury_runtime, _fx_runtime,
                              _reports_runtime, _control_runtime, control_db)
from test_profit_tax_postgresql import api, rights
from test_profit_tax_ledger_postgresql import _account, _open_month, post_pair, seed_profit_company
from test_reports_stock_postgresql import _item, _save
from app.core.security import hash_password
from app.models.account import Account
from app.models.accounting_period import AccountingPeriod
from app.models.bank_account import BankAccount
from app.models.company import Company
from app.models.control import ControlEvent
from app.models.counterparty import Counterparty
from app.models.document import Document
from app.models.document_line import DocumentLine
from app.models.journal_entry import JournalEntry
from app.models.payment import Payment
from app.models.trade_document import TradeDocument
from app.models.trade_document_line import TradeDocumentLine
from app.models.user import User
from app.services.treasury import today


pytestmark = pytest.mark.asyncio
BASE = {"reports.read", "journal_entries.read"}
FULL = BASE | {"users.read", "accounting_rules.read", "companies.update", "journal_entries.approve", "journal_entries.create",
               "trade_documents.read", "trade_documents.create", "trade_documents.confirm",
               "payments.read", "payments.manage", "counterparties.read", "bank_accounts.read",
               "cash_desks.read", "accounting.periods.read", "accounting.periods.manage",
               "documents.create", "documents.read", "documents.approve"}
URL = "https://example.test/api/v1/companies/{}/"


async def state(db, c, u):
    async with api(db, c, u) as client:
        response = await client.get(URL.format(c.id)+"control/status")
        assert response.status_code == 200, response.text[:240]
        return response.json()


async def item(db, c, u, kind, key=None):
    return next(x for x in (await state(db, c, u))["items"] if x["kind"] == kind
                and (key is None or x["target_id"] == key))


def decision(row, action, **fields):
    return dict(kind=row["kind"], target_id=row["target_id"], action=action, hash=row["hash"],
                reason="Перевірка підстави за документами", request_key=uuid4().hex, **fields)


async def send(db, c, u, data, expected=200):
    async with api(db, c, u) as client:
        res = await client.post(URL.format(c.id)+"control/actions", json=data)
        if expected is not None:
            assert res.status_code == expected, (res.status_code, res.text[:300])
            return res.json()
        return res.status_code


async def act(db, c, actor, kind, target_id, action, expected=200, **extra):
    row = await item(db, c, actor, kind, target_id)
    return await send(db, c, actor, decision(row, action, **extra), expected)


async def seed_control(db, browser=False, activate=True):
    c = Company(name="ТОВ «Вектор» · тестове підприємство")
    secret = hash_password("test-only-control") if browser else "SYNTHETIC"

    def user(name):
        return User(email=("control."+name if browser else uuid4().hex)+"@example.com",
                    first_name="Тест", last_name=name, password_hash=secret, is_active=True)

    author, reviewer, director = user("author"), user("reviewer"), user("director")
    db.add_all((c, author, reviewer, director))
    await db.flush()
    for u in (author, reviewer, director):
        await rights(db, c, u, FULL)
    for code in ("371", "681", "311"):
        credit = code == "681"
        gl = await _save(db, Account(company_id=c.id, code=code, name="Тест " + code, is_system=True,
                                     account_type="liability" if credit else "asset",
                                     normal_balance="credit" if credit else "debit"))
    bank = await _save(db, BankAccount(company_id=c.id, accounting_account_id=gl.id, name="Поточний рахунок",
                                      account_number="TEST-" + uuid4().hex, currency_code="UAH"))
    partner = await _save(db, Counterparty(company_id=c.id, name="ТОВ «Світанок»", counterparty_type="both"))
    day = today()
    await post_pair(db, c.id, author.id, day, "311", "361", "300000.00")
    common = dict(company_id=c.id, created_by=author.id, status="draft")
    await _save(db, Payment(**common, bank_account_id=bank.id, counterparty_id=partner.id, number="PAY-20",
                            payment_date=day, amount=Decimal("1250.00"), direction="outgoing", description="Тест"))
    if browser:
        ids = await _item(db, c)
        order = await _save(db, TradeDocument(**common, number="ЗМ-0024", direction="purchase", kind="order",
                            counterparty_id=partner.id, document_date=day, currency_code="UAH"))
        await _save(db, TradeDocumentLine(**ids, line_number=1, trade_document_id=order.id,
                                         quantity=Decimal(2), unit_price=Decimal("384.50")))
        doc = await _save(db, Document(**common, number="ПН-0037", document_type="receipt", document_date=day))
        await _save(db, DocumentLine(document_id=doc.id, product_id=ids["product_id"], warehouse_id=ids["warehouse_id"],
                                     quantity=Decimal(10), price=Decimal(42)))
    await closed_month(db, c)
    await db.commit()
    if activate:
        await act(db, c, director, "policy", c.id, "propose", limit="1000.00")
        await act(db, c, reviewer, "policy", c.id, "approve")
    return c, author, reviewer, director


async def closed_month(db, c):
    day = today().replace(day=1) - timedelta(days=1)
    await _open_month(db, c.id, day)
    period = await db.scalar(select(AccountingPeriod).where(AccountingPeriod.company_id == c.id,
                             AccountingPeriod.start_date == day.replace(day=1)))
    period.is_locked = True
    period.status = "closed"
    period.closed_at = datetime.now()
    await db.flush()
    return period


async def confirm(db, c, actor, pid, status):
    async with api(db, c, actor) as client:
        result = await client.post(URL.format(c.id)+f"payments/{pid}/confirm")
        assert result.status_code == status, (result.status_code, result.text[:210])
        return result.json()


async def test_payment_needs_different_people_and_authorized_exception(control_db):
    db = control_db
    c, a, r, d = await seed_control(db)
    p = await item(db, c, a, "payment")
    assert p["amount"] == "1250.00" and p["exception"] and p["actions"] == ["submit"]
    pid = p["target_id"]
    await confirm(db, c, a, pid, 409)
    await act(db, c, a, "payment", pid, "submit")
    await act(db, c, a, "payment", pid, "approve", 403)
    await act(db, c, r, "payment", pid, "approve")
    assert (await item(db, c, d, "payment"))["state"] == "exception"
    for actor in (a, r):
        await act(db, c, actor, "payment", pid, "allow", 403)
    await confirm(db, c, a, pid, 409)
    assert not await db.scalar(select(JournalEntry.id).where(JournalEntry.payment_id == pid))
    await act(db, c, d, "payment", pid, "allow")
    assert (await confirm(db, c, a, pid, 200))["status"] == "confirmed"
    assert len((await db.scalars(select(JournalEntry.id).where(JournalEntry.payment_id == pid))).all()) == 1
    assert not any(i["kind"] == "payment" for i in (await state(db, c, a))["items"])


async def test_policy_independence_stale_decision_and_unchanged_previous_limit(control_db):
    db = control_db
    c, a, r, d = await seed_control(db, activate=False)
    assert [i["kind"] for i in (await state(db, c, a))["items"]] == ["policy"]
    first = await item(db, c, d, "policy")
    event = decision(first, "propose", limit="1250.00")
    response = await send(db, c, d, event)
    assert response == await send(db, c, d, event)
    await send(db, c, d, dict(event, limit="100"), 409)
    await act(db, c, d, "policy", c.id, "approve", 403)
    await act(db, c, r, "policy", c.id, "approve")
    assert not (await item(db, c, a, "payment"))["exception"]
    await act(db, c, d, "policy", c.id, "propose", limit="500")
    assert (await state(db, c, a))["limit"] == "1250.00"
    await act(db, c, r, "policy", c.id, "reject")
    assert (await state(db, c, a))["limit"] == "1250.00"
    await send(db, c, d, decision(first, "propose", limit="100.00"), 409)


async def test_closed_period_reopening_is_independent_and_single_use(control_db):
    db = control_db
    c, a, r, d = await seed_control(db)
    key = (await item(db, c, a, "period"))["target_id"]
    url = URL.format(c.id)+f"accounting-periods/{key}/"
    async with api(db, c, a) as client:
        assert (await client.patch(url+"reopen")).status_code == 409
        await act(db, c, a, "period", key, "submit")
        await act(db, c, a, "period", key, "approve", 403)
        await act(db, c, r, "period", key, "approve")
        assert (await client.patch(url+"reopen")).status_code == 200
        assert (await client.patch(url+"close")).status_code == 200
        assert (await client.patch(url+"reopen")).status_code == 409
        assert (await item(db, c, a, "period"))["state"] == "stale"


async def test_treasury_one_approval_and_independent_overrun_before_posting(control_db):
    from test_treasury_postgresql import action_path, call, client_for, decide, request
    db = control_db
    c, a, r, d = await seed_control(db)
    bank = await db.scalar(select(BankAccount).where(BankAccount.company_id == c.id))
    party = await db.scalar(select(Counterparty).where(Counterparty.company_id == c.id))
    async with client_for(db, c, a) as client:
        payment = await call(client, "requests", request(bank, party, amount="1000.01"))
    pid = payment["payment_id"]
    assert (await item(db, c, r, "payment", pid))["state"] == "pending"
    async with client_for(db, c, r) as client:
        await call(client, action_path(pid), decide("approve"))
        await call(client, action_path(pid), decide("confirm"), 409)
    assert (await item(db, c, d, "payment", pid))["state"] == "exception"
    assert not await db.scalar(select(JournalEntry.id).where(JournalEntry.payment_id == pid))
    await act(db, c, d, "payment", pid, "allow")
    async with client_for(db, c, r) as client:
        await call(client, action_path(pid), decide("confirm"))
    assert await db.scalar(select(JournalEntry.id).where(JournalEntry.payment_id == pid))
    steps = list(await db.scalars(select(ControlEvent.action).where(ControlEvent.company_id == c.id,
                                   ControlEvent.kind == "payment", ControlEvent.target_id == pid).order_by(ControlEvent.id)))
    assert steps == ["submit", "approve", "allow"]


async def test_sensitive_changes_invalidate_approved_payment_and_finalized_rows_are_protected(control_db):
    db = control_db
    c, a, r, d = await seed_control(db)
    p = await db.scalar(select(Payment).where(Payment.company_id == c.id))
    pid = p.id
    p.amount = Decimal("1000.00")
    await db.commit()
    await act(db, c, a, "payment", pid, "submit")
    await act(db, c, r, "payment", pid, "approve")
    bank = await db.scalar(select(BankAccount).where(BankAccount.id == p.bank_account_id))
    bank.account_number = "CHANGED-" + uuid4().hex
    await db.commit()
    assert (await item(db, c, a, "payment"))["state"] == "stale"
    await confirm(db, c, a, pid, 409)
    await act(db, c, a, "payment", pid, "submit")
    stale = decision(await item(db, c, r, "payment"), "approve")
    p.amount = Decimal("900.01")
    await db.commit()
    await send(db, c, r, stale, 409)
    await act(db, c, a, "payment", pid, "submit")
    await act(db, c, r, "payment", pid, "approve")
    await confirm(db, c, a, pid, 200)
    with pytest.raises(DBAPIError):
        async with db.begin_nested():
            await db.execute(text("UPDATE payments SET amount=1 WHERE id=:pid"), {"pid": pid})


async def test_racing_decisions_select_one_outcome_and_replay_same_action(control_db):
    db = control_db
    c, a, r, d = await seed_control(db)
    payment = await item(db, c, a, "payment")
    # Use one override context for concurrent requests, independent database sessions.
    async with api(db, c, a) as client:
        url = URL.format(c.id)+"control/actions"
        submit = decision(payment, "submit")
        results = await asyncio.gather(*(client.post(url, json=submit) for _ in range(2)))
        assert [x.status_code for x in results] == [200, 200]
        assert results[0].json() == results[1].json()
    pending = await item(db, c, r, "payment")
    async with api(db, c, r) as client:
        results = await asyncio.gather(*(client.post(url, json=decision(pending, action))
                                         for action in ("approve", "reject")))
        assert sorted(x.status_code for x in results) == [200, 409]
    assert len(list(await db.scalars(select(ControlEvent.id).where(ControlEvent.company_id == c.id,
                    ControlEvent.kind == "payment")))) == 2


async def test_unauthorized_company_visibility_and_restricted_history(control_db):
    db = control_db
    c, a, r, d = await seed_control(db)
    other, limited = await seed_profit_company(db)
    await rights(db, c, limited, BASE)
    await db.commit()
    snapshot = await state(db, c, limited)
    assert snapshot["items"] == snapshot["decisions"] == [] and not snapshot["can_audit"]
    async with api(db, c, limited) as client:
        assert (await client.get(URL.format(c.id)+"control/history")).status_code == 403
        assert (await client.get(URL.format(other.id)+"control/status")).status_code == 403
    row = await item(db, c, a, "payment")
    await send(db, c, limited, decision(row, "submit"), 403)
    await send(db, c, a, dict(decision(row, "submit"), target_id=row["target_id"]+100000), 409)
    await send(db, c, a, dict(decision(row, "submit"), actor_id=r.id), 422)
    await send(db, c, a, dict(decision(row, "submit"), reason=" "), 422)
    await send(db, c, a, dict(decision(row, "submit"), limit="1000000.00"), 422)
    async with api(db, c, d) as client:
        events = (await client.get(URL.format(c.id)+"control/history?entity=control_events")).json()["rows"]
        assert [e["actor_id"] for e in events] == [r.id, d.id]
        assert all(e["entity"] == "control_events" for e in events)


async def test_rollback_withdraw_rejection_limits_and_period_lock(control_db):
    db = control_db
    c, a, r, d = await seed_control(db)
    p = await db.scalar(select(Payment).where(Payment.company_id == c.id))
    await act(db, c, a, "payment", p.id, "submit")
    await act(db, c, r, "payment", p.id, "reject")
    await confirm(db, c, a, p.id, 409)
    await act(db, c, a, "payment", p.id, "submit")
    await act(db, c, a, "payment", p.id, "withdraw")
    await act(db, c, a, "payment", p.id, "submit")
    await act(db, c, r, "payment", p.id, "approve")
    await act(db, c, d, "payment", p.id, "reject")
    await confirm(db, c, a, p.id, 409)
    await act(db, c, a, "payment", p.id, "submit")
    await act(db, c, r, "payment", p.id, "approve")
    await act(db, c, d, "payment", p.id, "allow")
    await act(db, c, d, "policy", c.id, "propose", limit="2000.00")
    await act(db, c, r, "policy", c.id, "approve")
    assert (await item(db, c, a, "payment"))["state"] == "stale"
    await confirm(db, c, a, p.id, 409)
    await act(db, c, a, "payment", p.id, "submit")
    await act(db, c, r, "payment", p.id, "approve")
    await db.execute(text("UPDATE accounting_periods SET status='closed',is_locked=true,closed_at=now() "
                          "WHERE company_id=:cid AND status='open'"), {"cid": c.id})
    await db.commit()
    assert (await item(db, c, a, "payment"))["state"] == "blocked"
    await confirm(db, c, a, p.id, 409)


@pytest.mark.parametrize("price,mode,expected,exception", [
    ("900", "exclusive", "1080.00", True), ("900", "inclusive", "900.00", False),
    ("0.005", None, "0.02", False)])
async def test_limit_agrees_with_invoice_vat_and_line_rounding(control_db, price, mode, expected, exception):
    from app.services.invoice_tax_calculation_service import calculate_invoice_payable_total
    db = control_db
    c, a, r, d = await seed_control(db)
    party = await db.scalar(select(Counterparty).where(Counterparty.company_id == c.id))
    ids = await _item(db, c)
    tax = dict(tax_rate_code="VAT20", tax_recognition_method="first_event", tax_price_mode=mode) if mode else {}
    lines = [TradeDocumentLine(**ids, line_number=i+1, quantity=Decimal(1), unit_price=Decimal(price), **tax)
             for i in range(1 if mode else 2)]
    doc = await _save(db, TradeDocument(company_id=c.id, number="INV", kind="invoice", direction="purchase",
                            created_by=a.id, document_date=today(), currency_code="UAH", status="draft",
                            counterparty_id=party.id, lines=lines))
    await db.commit()
    current = await item(db, c, a, "trade", doc.id)
    assert current["amount"] == expected
    assert Decimal(expected) == calculate_invoice_payable_total(doc)
    assert current["exception"] is exception
    await act(db, c, a, "trade", doc.id, "submit")
    await act(db, c, r, "trade", doc.id, "approve")
    assert (await item(db, c, d, "trade", doc.id))["state"] == ("exception" if exception else "approved")


async def test_control_preflight_and_database_rejects_spoofed_approval(control_db):
    db = control_db
    script = Path(__file__).resolve().parents[1] / "scripts/check_control_access.sql"
    assert (await db.execute(text(script.read_text()))).all() == []
    c, a, r, d = await seed_control(db)
    p = await item(db, c, a, "payment")
    await act(db, c, a, "payment", p["target_id"], "submit")
    for actor, claimed, code in ((a.id, a.id, "23514"), (a.id, r.id, "42501")):
        with pytest.raises(DBAPIError) as raised:
            async with db.begin_nested():
                await db.execute(text("SELECT set_config('erp.actor_id',:n,true)"), dict(n=str(actor)))
                await db.execute(text("""
                    INSERT INTO control_events(company_id,kind,target_id,prev_id,policy_id,source_hash,
                                               actor_id,action,request_hash,request_key,reason)
                    SELECT company_id,kind,target_id,id,policy_id,source_hash,:who,'approve',request_hash,
                           :key,'Спроба самопогодження' FROM control_events
                    WHERE company_id=:cid AND kind='payment' AND action='submit'
                """), dict(cid=c.id, who=claimed, key=uuid4().hex))
        assert raised.value.orig.sqlstate == code
    assert (await item(db, c, a, "payment"))["state"] == "pending"


async def test_history_cursor_and_observer_with_one_database_connection(control_db):
    from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine
    db = control_db
    c, a, r, d = await seed_control(db)
    await db.execute(text("SELECT erp_control_access(:cid,:actor,'/api/v1/example',200,'VIEW',NULL)"),
                     dict(cid=c.id, actor=d.id))
    await db.execute(text("SELECT set_config('erp.actor_id',:n,true)"), dict(n=str(d.id)))
    await db.execute(text("SELECT erp_control_access(:cid,:actor,'/api/v1/example',200,'VIEW',CAST(i as text)) "
                          "FROM generate_series(1,111) AS i"), dict(cid=c.id, actor=d.id))
    await db.commit()
    engine = create_async_engine(db.bind.url, pool_size=1, max_overflow=0, pool_timeout=1)
    try:
        async with AsyncSession(engine) as session, api(session, c, d) as client:
            url = URL.format(c.id)+"control/history?entity=/api/v1/example"
            res = await client.get(url)
            assert res.status_code == 200 and len(res.json()["rows"]) == 100
            page = res.json()
            second = (await client.get(url+"&before="+str(page["next"]))).json()
            assert len(second["rows"]) == 11 and second["next"] is None
            ids = [e["id"] for e in page["rows"]+second["rows"]]
            assert ids == sorted(set(ids), reverse=True)
    finally:
        await engine.dispose()


async def test_rule_must_be_chosen_and_cannot_be_substituted_at_posting(control_db):
    from test_control_documents_postgresql import _receipt
    from app.models.accounting_rule import AccountingRule
    from app.models.accounting_rule_line import AccountingRuleLine
    db = control_db
    c, a, r, d = await seed_control(db)
    doc, _, goods, creditors, rule = await _receipt(db, c, a, False)
    second = await _save(db, AccountingRule(
        company_id=c.id, code="R20B", name="Альтернативне правило", document_type="receipt",
        lines=[AccountingRuleLine(line_no=1, account_id=goods.id, side="debit", amount_source="document_total"),
               AccountingRuleLine(line_no=2, account_id=creditors.id, side="credit", amount_source="document_total")]))
    await db.commit()
    await act(db, c, a, "warehouse", doc.id, "submit", 409)
    await act(db, c, a, "warehouse", doc.id, "submit", rule_id=rule.id)
    await act(db, c, r, "warehouse", doc.id, "approve")
    async with api(db, c, d) as client:
        url = URL.format(c.id)+f"documents/{doc.id}/post"
        assert (await client.post(url, json=dict(accounting_rule_id=second.id))).status_code == 409
        assert (await client.post(url, json=dict(accounting_rule_id=rule.id))).status_code == 200
    await db.refresh(doc)
    assert doc.accounting_rule_id == rule.id


async def test_role_loss_before_decision_and_tenant_isolation(control_db):
    db = control_db
    c, a, r, d = await seed_control(db)
    payment = await item(db, c, a, "payment")
    await act(db, c, a, "payment", payment["target_id"], "submit")
    pending = await item(db, c, r, "payment")
    await db.execute(text("UPDATE user_company_roles SET is_active=false WHERE user_id=:actor AND company_id=:c"),
                     dict(actor=r.id, c=c.id))
    await db.commit()
    await send(db, c, r, decision(pending, "approve"), 403)
    assert (await item(db, c, d, "payment"))["state"] == "pending"
    other, owner = await seed_profit_company(db)
    await rights(db, other, owner, FULL)
    await db.commit()
    await send(db, other, owner, decision(pending, "approve"), 409)
    assert not (await state(db, other, owner))["decisions"]


async def test_payment_reversal_at_kyiv_midnight_preserves_instant_and_business_day(control_db):
    from datetime import time, timezone
    from unittest.mock import patch
    from zoneinfo import ZoneInfo
    db = control_db
    c, a, r, d = await seed_control(db)
    pid = (await item(db, c, a, "payment"))["target_id"]
    await act(db, c, a, "payment", pid, "submit")
    await act(db, c, r, "payment", pid, "approve")
    await act(db, c, d, "payment", pid, "allow")
    payment = await db.get(Payment, pid)
    day = payment.payment_date
    midnight = datetime.combine(day, time(), ZoneInfo("Europe/Kyiv")).astimezone(timezone.utc)
    assert midnight.date() < day
    with patch("app.services.payment_lifecycle_service.datetime") as clock:
        clock.now.return_value = midnight
        await confirm(db, c, a, pid, 200)
        clock.now.return_value = midnight + timedelta(minutes=1)
        async with api(db, c, a) as client:
            response = await client.post(URL.format(c.id)+f"payments/{pid}/cancel")
            assert response.status_code == 200, response.text[:150]
    await db.refresh(payment)
    assert payment.cancelled_at == midnight + timedelta(minutes=1)
    assert payment.cancellation_entry_date == day
    with pytest.raises(DBAPIError) as changed:
        async with db.begin_nested():
            await db.execute(text("UPDATE payments SET cancellation_entry_date=NULL WHERE id=:pid"), {"pid": pid})
    assert changed.value.orig.sqlstate == "23514"
    entries = (await db.scalars(select(JournalEntry).where(JournalEntry.payment_id == pid)
                                .order_by(JournalEntry.id))).all()
    assert [row.entry_date for row in entries] == [day, day]
    assert entries[1].reversal_of_id == entries[0].id


@pytest.mark.parametrize("legacy", [True, False])
async def test_midnight_debt_preserves_legacy_utc_and_new_posting_date(control_db, legacy):
    from datetime import time, timezone
    from test_reports_debt_postgresql import _bill, _stamp, _view, NEXT_DAY
    db = control_db
    c, u = await seed_profit_company(db)
    receivable = await _bill(db, c, u)
    tomorrow = NEXT_DAY + timedelta(days=1)
    late = datetime.combine(NEXT_DAY, time(23), tzinfo=timezone.utc)
    await _save(db, Payment(company_id=c.id, counterparty_id=receivable.counterparty_id,
        number="NIGHT", created_by=u.id, direction="incoming", payment_date=NEXT_DAY, amount=Decimal("50"),
        status="cancelled", confirmed_at=_stamp(NEXT_DAY), cancelled_at=late, cancelled_by=u.id,
        cancellation_entry_date=None if legacy else tomorrow))
    closing = (await _view(db, c, NEXT_DAY, "statement"))["rows"][-1]["values"]["closing"]
    assert closing == ("100.01" if legacy else "50.01")
    later = (await _view(db, c, tomorrow, "statement"))["rows"][-1]["values"]["closing"]
    assert later == "100.01"

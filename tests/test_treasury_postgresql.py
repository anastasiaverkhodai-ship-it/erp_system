"""Treasury on a private fully migrated cluster, with JWT, actual roles and journal."""
import asyncio
from collections import Counter
from contextlib import asynccontextmanager
from datetime import timedelta
from decimal import Decimal
from pathlib import Path
from uuid import uuid4

import pytest
from sqlalchemy import select, text
from sqlalchemy.exc import DBAPIError

from treasury_fixtures import _profit_runtime, _management_runtime, _treasury_runtime, treasury_db
from test_profit_tax_postgresql import api, rights
from test_profit_tax_ledger_postgresql import _account, post_pair
from test_treasury_sources_postgresql import _line
from app.core.security import hash_password
from app.models.account import Account
from app.models.bank_account import BankAccount
from app.models.bank_statement_reconciliation import BankStatementReconciliation as Link
from app.models.company import Company
from app.models.counterparty import Counterparty
from app.models.journal_entry import JournalEntry
from app.models.journal_entry_line import JournalEntryLine
from app.models.payment import Payment
from app.models.treasury import TreasuryEvent
from app.models.user import User
from app.services.treasury import today


pytestmark = pytest.mark.asyncio
READ = ("journal_entries.read", "reports.read", "payments.read", "counterparties.read",
        "bank_accounts.read", "cash_desks.read")
MANAGE = (*READ, "payments.manage")
FULL = (*MANAGE, "journal_entries.approve")


async def seed_treasury(db, browser=False, author_rights=FULL, reviewer_rights=FULL):
    company = Company(name="Тестове підприємство")
    secret = hash_password("test-only-treasury") if browser else "SYNTHETIC"

    def user(role):
        name = "treasury." + role if browser else uuid4().hex
        return User(email=name+"@example.com", password_hash=secret, first_name="Тест",
                    last_name=role, is_active=True)

    author, reviewer = user("author"), user("reviewer")
    db.add_all((company, author, reviewer))
    await db.flush()
    await rights(db, company, author, author_rights)
    await rights(db, company, reviewer, reviewer_rights)
    for code in ("371", "681", "311"):
        credit = code == "681"
        account = Account(company_id=company.id, code=code, name="Тест " + code, is_system=True,
                          account_type="liability" if credit else "asset",
                          normal_balance="credit" if credit else "debit")
        db.add(account)
    await db.flush()
    bank = BankAccount(company_id=company.id, accounting_account_id=account.id, name="Поточний рахунок",
                       account_number="TEST-" + uuid4().hex, currency_code="UAH")
    partner = Counterparty(company_id=company.id, name="ТОВ «Тестовий партнер»")
    db.add_all((bank, partner))
    await db.flush()
    await post_pair(db, company.id, author.id, today(), "311", "361", "300000.00")
    await db.commit()
    return company, author, reviewer, bank, partner


@asynccontextmanager
async def client_for(db, company, user):
    async with api(db, company, user) as client:
        client.base_url = f"https://example.test/api/v1/companies/{company.id}/treasury/"
        yield client


async def call(client, path, data=None, status=200):
    response = await (client.get(path) if data is None else client.post(path, json=data))
    assert response.status_code == status, (path, response.status_code, response.text[:260])
    if status == 200:
        assert response.headers["cache-control"] == "no-store"
    return response.json()


def request(bank, partner, amount="100.01", **extra):
    return dict(dict(kind="bank", resource_id=bank.id, counterparty_id=partner.id, amount=amount,
                     number=uuid4().hex, request_key=uuid4().hex, direction="outgoing",
                     payment_date=today().isoformat(), description="Тестова поставка"), **extra)


def decide(action, **extra):
    return dict(action=action, request_key=uuid4().hex, **extra)


def action_path(pid):
    return f"payments/{pid}/actions"


async def test_request_independent_approval_reservation_posting_and_manual_match(treasury_db):
    db = treasury_db
    c, a, r, bank, party = await seed_treasury(db)
    async with client_for(db, c, a) as client:
        assert (await call(client, "status"))["total"]["available"] == "300000.00"
        data = request(bank, party)
        first, retry = await asyncio.gather(call(client, "requests", data), call(client, "requests", data))
        assert first == retry and first["action"] == "submit"
        pid = first["payment_id"]
        await call(client, "requests", dict(data, amount="700.00"), 409)
        await call(client, action_path(pid), decide("approve"), 403)
        await call(client, action_path(pid), decide("confirm"), 409)
        status = await call(client, "status")
        assert status["payments"][0]["state"] == "pending"
        assert status["calendar"][0]["pending"] == "100.01"
        assert status["total"]["available"] == "300000.00"
        old = f"https://example.test/api/v1/companies/{c.id}/payments/{pid}"
        for cmd in ("confirm", "cancel"):
            assert (await client.post(f"{old}/{cmd}")).status_code == 409
    async with client_for(db, c, r) as client:
        approve = decide("approve")
        accepted = await call(client, action_path(pid), approve)
        assert await call(client, action_path(pid), approve) == accepted
        status = await call(client, "status")
        assert status["total"]["reserved"] == "100.01"
        assert status["total"]["available"] == status["total"]["closing"] == "299899.99"
        assert not await db.scalar(select(JournalEntry.id).where(JournalEntry.payment_id == pid))
        assert (await client.post(f"{old}/confirm")).status_code == 409
        confirm = decide("confirm")
        posted = await call(client, action_path(pid), confirm)
        assert await call(client, action_path(pid), confirm) == posted
        await call(client, action_path(pid), decide("confirm"), 409)
        view = await call(client, "status")
        assert view["total"]["reserved"] == "0.00"
        assert view["total"]["available"] == view["total"]["closing"] == "299899.99"
        assert view["reconciliation"]["unmatched_payments"][0]["id"] == pid
        entry = (await db.scalars(select(JournalEntry).where(JournalEntry.payment_id == pid))).one()
        assert entry.status == "posted"
        legs = list(await db.scalars(select(JournalEntryLine).where(JournalEntryLine.journal_entry_id == entry.id)))
        assert len(legs) == 2 and sum(x.debit for x in legs) == sum(x.credit for x in legs) == Decimal("100.01")
        assert next(x for x in legs if x.credit).account_id == bank.accounting_account_id
        line = await _line(db, c, bank, "-100.01", today())
        await db.commit()
        check = await call(client, "status")
        assert check["reconciliation"]["lines"][0]["candidate_ids"] == [pid]
        assert check["resources"][0]["blocked"] and check["total"]["available"] is None
        match = dict(line_id=line.id, payment_id=pid, request_key=uuid4().hex)
        record = await call(client, "reconcile", match)
        assert await call(client, "reconcile", match) == record
        assert (await db.get(Link, record["reconciliation_id"])).matched_amount == Decimal("100.01")
        await call(client, "reconcile", dict(match, request_key=uuid4().hex), 409)
        after = await call(client, "status")
        assert after["total"]["available"] == "299899.99"
        assert after["reconciliation"]["matched_count"] == 1
        assert not after["reconciliation"]["unmatched_payments"]
        assert [x["action"] for x in after["payments"][0]["history"]] == [
            "submit", "approve", "confirm", "reconcile"]
        assert (await db.scalars(select(JournalEntry.id).where(JournalEntry.payment_id == pid))).one() == entry.id


async def _approved(db, c, a, r, bank, party, amount="300.01", **changes):
    async with client_for(db, c, a) as client:
        created = await call(client, "requests", request(bank, party, amount, **changes))
    async with client_for(db, c, r) as client:
        await call(client, action_path(created["payment_id"]), decide("approve"))
    return created["payment_id"]


async def test_statement_first_requires_specific_line_and_atomic_post_then_unmatch_before_reversal(treasury_db):
    from app.services.bank_statement_reconciliation_service import reverse_bank_statement_reconciliation
    db = treasury_db
    c, a, r, bank, party = await seed_treasury(db)
    pid = await _approved(db, c, a, r, bank, party)
    line = await _line(db, c, bank, "-300.01", today())
    await db.commit()
    async with client_for(db, c, r) as client:
        status = await call(client, "status")
        assert status["payments"][0]["statement_line_id"] == line.id
        assert status["payments"][0]["actions"] == ["confirm_match"]
        await call(client, action_path(pid), decide("confirm"), 409)
        await call(client, action_path(pid), decide("confirm_match", statement_line_id=line.id+1), 409)
        assert not await db.scalar(select(JournalEntry.id).where(JournalEntry.payment_id == pid))
        data = decide("confirm_match", statement_line_id=line.id)
        first = await call(client, action_path(pid), data)
        assert await call(client, action_path(pid), data) == first
        view = await call(client, "status")
        assert view["reconciliation"]["matched_count"] == 1
        assert view["total"]["available"] == "299699.99"
        assert view["payments"][0]["history"][-1]["action"] == "reconcile"
        old = f"https://example.test/api/v1/companies/{c.id}/payments/{pid}/cancel"
        assert (await client.post(old)).status_code == 409
        assert (await call(client, "status"))["total"]["balance"] == "299699.99"
        rid = view["payments"][0]["history"][-1]["reconciliation_id"]
        await reverse_bank_statement_reconciliation(db, company_id=c.id, reconciliation_id=rid, reversed_by=r.id)
        await db.commit()
        assert (await client.post(old)).status_code == 200
        after = await call(client, "status")
        assert after["total"]["balance"] == "300000.00"
        assert after["payments"][0]["state"] == "cancelled"
        assert after["reconciliation"]["lines"][0]["status"] == "reversed"
        assert after["total"]["available"] is None
        rows = (await db.scalars(select(JournalEntry).where(JournalEntry.payment_id == pid))).all()
        assert len(rows) == 2 and sum(x.reversal_of_id is not None for x in rows) == 1


async def test_approval_race_no_double_claim_and_withdrawal_releases_funds(treasury_db):
    db = treasury_db
    c, a, r, bank, party = await seed_treasury(db)
    async with client_for(db, c, a) as client:
        ids = [(await call(client, "requests", request(bank, party, "190000.01")))["payment_id"]
               for _ in range(2)]
        await call(client, action_path(ids[0]), decide("reject", reason="Відхилено"), 403)
    async with client_for(db, c, r) as client:
        responses = await asyncio.gather(*(client.post(action_path(x), json=decide("approve")) for x in ids))
        assert sorted(res.status_code for res in responses) == [200, 409]
        winner = next(res.json()["payment_id"] for res in responses if res.status_code == 200)
        loser = next(x for x in ids if x != winner)
        view = await call(client, "status")
        assert view["total"]["reserved"] == "190000.01"
        assert view["total"]["available"] == "109999.99"
        assert view["total"]["closing"] == "-80000.02"
        await call(client, action_path(loser), decide("approve"), 409)
        await call(client, action_path(winner), decide("withdraw", reason="Зміна дати"), 409)
    async with client_for(db, c, a) as client:
        data = decide("withdraw", reason="Перенесення дати")
        cancelled = await call(client, action_path(winner), data)
        assert await call(client, action_path(winner), data) == cancelled
        assert (await call(client, "status"))["total"]["available"] == "300000.00"
    async with client_for(db, c, r) as client:
        await call(client, action_path(loser), decide("reject"), 422)
        await call(client, action_path(loser), decide("reject", reason="Неактуальний рахунок"))
        status = await call(client, "status")
        assert {p["state"] for p in status["payments"]} == {"rejected", "withdrawn"}
        assert status["total"]["closing"] == "300000.00"
        assert not await db.scalar(select(JournalEntry.id).where(JournalEntry.payment_id.in_(ids)))


async def test_recheck_after_other_debit_overdue_and_reject_premature_confirmation(treasury_db):
    db = treasury_db
    c, a, r, bank, party = await seed_treasury(db)
    pid = await _approved(db, c, a, r, bank, party, "280000")
    due = (today()+timedelta(days=10)).isoformat()
    second = await _approved(db, c, a, r, bank, party, "1000", payment_date=due)
    async with client_for(db, c, a) as client:
        await call(client, action_path(second), decide("confirm"), 409)
        before = await call(client, "forecast", dict(days=3, minimum="21000"))
        assert before["total"]["available"] == "19000.00"
        assert before["total"]["closing"] == "20000.00"
        assert before["total"]["shortfall"] == "1000.00"
        await post_pair(db, c.id, r.id, today(), "631", "311", "25000")
        await db.commit()
        await call(client, action_path(pid), decide("confirm"), 409)
        assert (await call(client, "status"))["resources"][0]["blocked"]
        assert not await db.scalar(select(JournalEntry.id).where(JournalEntry.payment_id == pid))
        assert (await db.get(Payment, pid)).status == "draft"


@pytest.mark.parametrize("perms", [(), READ[:2], READ[:-1], (*MANAGE[1:], "journal_entries.approve")])
async def test_access_denied_without_all_read_rights(treasury_db, perms):
    db = treasury_db
    c, a, _, bank, party = await seed_treasury(db, author_rights=perms)
    async with client_for(db, c, a) as client:
        await call(client, "status", None, 403)
        await call(client, "forecast", dict(days=1), 403)
        await call(client, "requests", request(bank, party), 403)


async def test_tenant_isolation_readonly_and_permission_separation(treasury_db):
    db = treasury_db
    c, a, r, bank, party = await seed_treasury(db, reviewer_rights=MANAGE)
    c2, viewer, other, bank2, party2 = await seed_treasury(db, author_rights=READ)
    async with client_for(db, c, a) as client:
        await call(client, "requests", request(bank2, party), 409)
        await call(client, "requests", request(bank, party2), 409)
        pid = (await call(client, "requests", request(bank, party)))["payment_id"]
    async with client_for(db, c, r) as client:
        await call(client, action_path(pid), decide("approve"), 403)
        await call(client, action_path(pid), decide("reject", reason="Немає підстав"), 403)
    async with client_for(db, c2, viewer) as client:
        status = await call(client, "status")
        assert not status["can_manage"] and not status["counterparties"] and not status["payments"]
        await call(client, "requests", request(bank2, party2), 403)
        await call(client, "reconcile", dict(line_id=1, payment_id=pid, request_key=uuid4().hex), 403)
        await call(client, f"https://example.test/api/v1/companies/{c.id}/treasury/status", None, 403)
    async with client_for(db, c2, other) as client:
        await call(client, action_path(pid), decide("approve"), 409)
    async with client_for(db, c, None) as client:
        assert (await client.get("status")).status_code == 401


async def test_existing_draft_submitted_without_duplication_and_frozen_after_submission(treasury_db):
    from app.services.payment_lifecycle_service import create_payment_draft
    db = treasury_db
    c, a, r, bank, party = await seed_treasury(db)
    p = await create_payment_draft(db, company_id=c.id, counterparty_id=party.id, contract_id=None,
        number=uuid4().hex, direction="outgoing", payment_date=today(), currency_code="UAH",
        amount=Decimal("125.01"), created_by=a.id, bank_account_id=bank.id)
    await db.commit()
    async with client_for(db, c, a) as client:
        assert (await call(client, "status"))["total"]["closing"] == "300000.00"
        await call(client, action_path(p.id), decide("submit"))
        assert (await call(client, "status"))["total"]["closing"] == "299874.99"
    for patch in ("amount=1", "description='bad'", "payment_date=payment_date+1", "bank_account_id=NULL"):
        with pytest.raises(DBAPIError) as failure:
            async with db.begin_nested():
                await db.execute(text(f"UPDATE payments SET {patch} WHERE id=:pid"), {"pid": p.id})
        assert failure.value.orig.sqlstate == "P1717"
    assert (await db.scalars(select(Payment.id).where(Payment.company_id == c.id))).all() == [p.id]


async def test_income_unavailable_until_actual_confirmation_and_ambiguous_evidence_is_not_matched(treasury_db):
    db = treasury_db
    c, a, r, bank, party = await seed_treasury(db)
    async with client_for(db, c, a) as client:
        pid = (await call(client, "requests", request(bank, party, "500.01", direction="incoming")))["payment_id"]
        before = await call(client, "status")
        assert before["total"]["available"] == "300000.00" and before["total"]["closing"] == "300500.01"
        await call(client, action_path(pid), decide("confirm"))
        line = await _line(db, c, bank, "500.01", today())
        await _line(db, c, bank, "500.01", today())
        await db.commit()
        after = await call(client, "status")
        assert after["total"]["available"] == after["total"]["closing"] == "300500.01"
        assert all(item["status"] == "ambiguous" for item in after["reconciliation"]["lines"])
        await call(client, "reconcile", dict(request_key=uuid4().hex, line_id=line.id, payment_id=pid), 409)
        assert not await db.scalar(select(Link.id).where(Link.company_id == c.id))


async def test_runtime_treasury_preflight(treasury_db):
    sql = Path(__file__).resolve().parents[1] / "scripts/check_treasury_access.sql"
    assert (await treasury_db.execute(text(sql.read_text()))).all() == []


async def test_cash_payment_api_retains_desk_and_missing_opening_prevents_reservation(treasury_db):
    from app.models.cash_desk import CashDesk
    db = treasury_db
    c, a, r, bank, party = await seed_treasury(db)
    gl = await _account(db, c.id, "301")
    desk = CashDesk(company_id=c.id, name="Каса", code="01", currency_code="UAH", accounting_account_id=gl.id)
    db.add(desk)
    await db.commit()
    async with client_for(db, c, a) as client:
        url = f"https://example.test/api/v1/companies/{c.id}/payments"
        payload = dict(counterparty_id=party.id, cash_desk_id=desk.id, number=uuid4().hex,
                       direction="outgoing", payment_date=today().isoformat(), currency_code="UAH", amount="5.00")
        draft = await call(client, url, payload, 201)
        pid = draft["id"]
        saved = (await client.get(f"{url}/{pid}")).json()
        assert saved == draft and saved["cash_desk_id"] == desk.id and saved["bank_account_id"] is None
        await call(client, action_path(pid), decide("submit"))
    async with client_for(db, c, r) as client:
        await call(client, action_path(pid), decide("approve"), 409)
        assert (await call(client, "status"))["total"]["reserved"] == "0.00"
        assert not await db.scalar(select(JournalEntry.id).where(JournalEntry.payment_id == pid))


async def test_future_posted_payment_is_reserved_and_forecast_only_once(treasury_db):
    from test_profit_tax_ledger_postgresql import _open_month
    from app.services.payment_lifecycle_service import create_payment_draft, confirm_payment
    db = treasury_db
    c, a, r, bank, party = await seed_treasury(db)
    tomorrow = today() + timedelta(days=1)
    await _open_month(db, c.id, tomorrow)
    p = await create_payment_draft(db, company_id=c.id, counterparty_id=party.id, contract_id=None,
        number=uuid4().hex, direction="outgoing", payment_date=tomorrow, currency_code="UAH",
        amount=Decimal("20.03"), created_by=a.id, bank_account_id=bank.id)
    await confirm_payment(db, company_id=c.id, payment_id=p.id, confirmed_by=r.id)
    await db.commit()
    async with client_for(db, c, a) as client:
        one = await call(client, "forecast", dict(days=1))
        assert one["total"]["balance"] == one["total"]["closing"] == "300000.00"
        assert one["payments"][0]["state"] == "scheduled"
        assert one["total"]["reserved"] == "20.03" and one["total"]["available"] == "299979.97"
        assert (await call(client, "status"))["total"]["closing"] == "299979.97"

"""Source-specific spending and independent approval in the migrated application role."""
from datetime import timedelta
from decimal import Decimal
from uuid import uuid4

import pytest
from sqlalchemy import select, text
from sqlalchemy.exc import DBAPIError

from app.models.cash_desk import CashDesk
from app.models.payroll_disbursement import CashDeskOpeningEvidence, CashDeskOpeningReview
from app.models.treasury import TreasuryEvent
from app.services.treasury import today
from treasury_fixtures import _profit_runtime, _management_runtime, _treasury_runtime, treasury_db
from test_profit_tax_ledger_postgresql import _account
from test_treasury_postgresql import (
    READ, action_path, call, client_for, decide, request, seed_treasury,
)
from test_treasury_sources_postgresql import _add

pytestmark = pytest.mark.asyncio


async def test_real_cash_receipt_reserve_and_payment_do_not_borrow_bank_funds(treasury_db):
    db = treasury_db
    c, a, r, bank, party = await seed_treasury(db)
    gl = await _account(db, c.id, "301")
    desk = await _add(db, CashDesk(company_id=c.id, name="Каса", code="01",
                                   accounting_account_id=gl.id, currency_code="UAH"))
    opened = await _add(db, CashDeskOpeningEvidence(
        company_id=c.id, cash_desk_id=desk.id, effective_date=today()-timedelta(days=1),
        declared_amount=Decimal(0), currency_code="UAH", evidence_reference="SYNTHETIC", attested_by=a.id))
    await _add(db, CashDeskOpeningReview(company_id=c.id, opening_evidence_id=opened.id,
                                       reviewed_by=r.id, review_reference="SYNTHETIC TEST ONLY"))
    await db.commit()
    async with client_for(db, c, a) as client:
        income = request(desk, party, "136.28", kind="cash", direction="incoming")
        receipt = await call(client, "requests", income)
        await call(client, action_path(receipt["payment_id"]), decide("confirm"))
        ids = [(await call(client, "requests", request(desk, party, amount, kind="cash")))["payment_id"]
               for amount in ("136.29", "136.28")]
    async with client_for(db, c, r) as client:
        await call(client, action_path(ids[0]), decide("approve"), 409)
        await call(client, action_path(ids[0]), decide("reject", reason="Недостатньо в касі"))
        await call(client, action_path(ids[1]), decide("approve"))
        before = await call(client, "status")
        assert before["total"]["available"] == "300000.00"
        assert before["total"]["balance"] == "300136.28"
        assert before["total"]["reserved"] == "136.28"
        await call(client, action_path(ids[1]), decide("confirm"))
        after = await call(client, "status")
        cash = next(x for x in after["resources"] if x["kind"] == "cash")
        assert cash["available"] == cash["balance"] == cash["reserved"] == "0.00"
        assert after["total"]["available"] == after["total"]["closing"] == "300000.00"


async def test_database_denies_self_approval_and_unauthorized_decision(treasury_db):
    db = treasury_db
    c, a, r, bank, party = await seed_treasury(db, reviewer_rights=READ)
    async with client_for(db, c, a) as client:
        pid = (await call(client, "requests", request(bank, party)))["payment_id"]
    for actor, state in ((a.id, "23514"), (r.id, "42501")):
        with pytest.raises(DBAPIError) as failure:
            async with db.begin_nested():
                await db.execute(text("""
                    INSERT INTO treasury_events (company_id,sequence_no,payment_id,actor_id,action,
                                                source_account_id,request_key,request_hash)
                    SELECT company_id,sequence_no+1,payment_id,:actor,'approve',source_account_id,:key,request_hash
                    FROM treasury_events WHERE company_id=:company AND payment_id=:pid
                """), dict(actor=actor, key=uuid4().hex, company=c.id, pid=pid))
        assert failure.value.orig.sqlstate == state
    assert list(await db.scalars(select(TreasuryEvent.action).where(TreasuryEvent.company_id == c.id))) == ["submit"]

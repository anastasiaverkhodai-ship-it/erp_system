"""Only the private PostgreSQL cluster and disposable Unix socket may be used here."""
import asyncio
import os
from pathlib import Path

import pytest
import uvicorn
from sqlalchemy import select

from treasury_fixtures import _profit_runtime, _management_runtime, _treasury_runtime, treasury_db
from test_treasury_postgresql import seed_treasury

from app.core.database import engine
from app.main import app
from app.models.payment import Payment
from app.models.treasury import TreasuryEvent


@pytest.mark.asyncio
async def test_treasury_panel(treasury_db):
    db = treasury_db
    assert engine.url == db.bind.url
    directory = Path(engine.url.query["host"])
    assert directory == Path(os.environ["PGHOST"]) and directory.stat().st_mode & 0o077 == 0
    assert engine.url.database == os.environ["PGDATABASE"] and not Path(".env").exists()
    socket = directory / "treasury.sock"
    assert not socket.exists()

    company, author, reviewer, bank, partner = await seed_treasury(db, browser=True)
    await db.commit()
    server = uvicorn.Server(uvicorn.Config(app, uds=str(socket), access_log=False, log_level="warning"))
    handle = asyncio.create_task(server.serve())
    proc = None
    try:
        for _ in range(100):
            if server.started:
                break
            await asyncio.sleep(.05)
        assert server.started
        env = {k: os.environ[k] for k in ("PATH", "HOME", "LC_ALL", "NODE_PATH", "ERP_TEST_CHROMIUM", "ERP_TEST_TREASURY_PREVIEW")
               if k in os.environ}
        js = Path(__file__).with_suffix(".cjs")
        proc = await asyncio.create_subprocess_exec(
            "node", str(js), str(socket), str(company.id), str(bank.id), str(partner.id), env=env)
        assert await asyncio.wait_for(proc.wait(), timeout=120) == 0
        events = (await db.scalars(select(TreasuryEvent).where(
            TreasuryEvent.company_id == company.id).order_by(TreasuryEvent.sequence_no))).all()
        assert [e.action for e in events] == ["submit", "expect", "submit", "expect", "approve"]
        assert [e.actor_id for e in events] == [author.id] * 4 + [reviewer.id]
        assert events[-1].payment_id == events[0].payment_id
        payments = (await db.scalars(select(Payment).where(
            Payment.company_id == company.id, Payment.id.in_([e.payment_id for e in events])))).all()
        assert len(payments) == 4 and all(p.status == "draft" for p in payments)
    finally:
        if proc and proc.returncode is None:
            proc.terminate()
            await proc.wait()
        server.should_exit = True
        await handle

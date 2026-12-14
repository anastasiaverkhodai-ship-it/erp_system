"""Only the private PostgreSQL cluster and disposable Unix socket may be used here."""
import asyncio
import os
from pathlib import Path

import pytest
import uvicorn
from sqlalchemy import select

from fx_fixtures import _profit_runtime, _management_runtime, _treasury_runtime, _fx_runtime, treasury_db, fx_db, fx_feed
from test_fx_postgresql import seed_fx

from app.core.database import engine
from app.main import app
from app.models.fx import FxEvent
from app.models.journal_entry import JournalEntry


@pytest.mark.asyncio
async def test_fx_panel(fx_db, fx_feed):
    db = fx_db
    assert engine.url == db.bind.url
    directory = Path(engine.url.query["host"])
    assert directory == Path(os.environ["PGHOST"]) and directory.stat().st_mode & 0o077 == 0
    assert engine.url.database == os.environ["PGDATABASE"] and not Path(".env").exists()
    socket = directory / "fx.sock"
    assert not socket.exists()

    company, user, bank, uah_bank, partner, revenue = await seed_fx(db, browser=True)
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
        env = {k: os.environ[k] for k in ("PATH", "HOME", "LC_ALL", "NODE_PATH", "ERP_TEST_CHROMIUM", "ERP_TEST_FX_PREVIEW")
               if k in os.environ}
        js = Path(__file__).with_suffix(".cjs")
        proc = await asyncio.create_subprocess_exec(
            "node", str(js), str(socket), str(company.id), str(bank.id), str(uah_bank.id),
            str(partner.id), str(revenue.id), env=env)
        assert await asyncio.wait_for(proc.wait(), timeout=120) == 0
        events = (await db.scalars(select(FxEvent).where(
            FxEvent.company_id == company.id).order_by(FxEvent.sequence_no))).all()
        assert [e.kind for e in events] == ["buy", "receivable", "settle", "revalue"]
        assert {e.actor_id for e in events} == {user.id}
        assert len({e.request_key for e in events}) == 4
        entries = list(await db.scalars(select(JournalEntry).where(
            JournalEntry.company_id == company.id, JournalEntry.id.in_([e.journal_id for e in events]))))
        assert len(entries) == 4 and all(e.status == "posted" for e in entries)
    finally:
        if proc and proc.returncode is None:
            proc.terminate()
            await proc.wait()
        server.should_exit = True
        await handle

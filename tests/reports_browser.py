"""Only the private PostgreSQL cluster and disposable Unix socket may be used here."""
import asyncio
import os
from pathlib import Path

import pytest
import uvicorn
from sqlalchemy import select

from reports_fixtures import _profit_runtime, _management_runtime, _treasury_runtime, _fx_runtime, _reports_runtime, reports_db
from test_reports_postgresql import seed_reports

from app.core.database import engine
from app.main import app
from app.models.journal_entry import JournalEntry


@pytest.mark.asyncio
async def test_reports_panel(reports_db):
    db = reports_db
    assert engine.url == db.bind.url
    directory = Path(engine.url.query["host"])
    assert directory == Path(os.environ["PGHOST"]) and directory.stat().st_mode & 0o077 == 0
    assert engine.url.database == os.environ["PGDATABASE"] and not Path(".env").exists()
    socket = directory / "reports.sock"
    assert not socket.exists()

    company, _ = await seed_reports(db, browser=True)
    await db.commit()
    entries = select(JournalEntry.id, JournalEntry.status).where(
        JournalEntry.company_id == company.id).order_by(JournalEntry.id)
    before = (await db.execute(entries)).all()
    assert before
    server = uvicorn.Server(uvicorn.Config(app, uds=str(socket), access_log=False, log_level="warning"))
    handle = asyncio.create_task(server.serve())
    proc = None
    try:
        for _ in range(100):
            if server.started:
                break
            await asyncio.sleep(.05)
        assert server.started
        env = {k: os.environ[k] for k in ("PATH", "HOME", "LC_ALL", "NODE_PATH", "ERP_TEST_CHROMIUM", "ERP_TEST_REPORTS_PREVIEW")
               if k in os.environ}
        js = Path(__file__).with_suffix(".cjs")
        proc = await asyncio.create_subprocess_exec(
            "node", str(js), str(socket), str(company.id), env=env)
        assert await asyncio.wait_for(proc.wait(), timeout=120) == 0
        assert (await db.execute(entries)).all() == before
    finally:
        if proc and proc.returncode is None:
            proc.terminate()
            await proc.wait()
        server.should_exit = True
        await handle

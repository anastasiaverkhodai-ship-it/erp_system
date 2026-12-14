"""Only the private PostgreSQL cluster and disposable Unix socket may be used here."""
import asyncio
import os
from pathlib import Path

import pytest
import uvicorn
from sqlalchemy import select

from control_fixtures import (_profit_runtime, _management_runtime, _treasury_runtime, _fx_runtime,
                              _reports_runtime, _control_runtime, control_db)
from test_control_postgresql import seed_control

from app.core.database import engine
from app.main import app
from app.models.control import ControlEvent
from app.models.payment import Payment


@pytest.mark.asyncio
async def test_control_panel(control_db):
    db = control_db
    assert engine.url == db.bind.url
    directory = Path(engine.url.query["host"])
    assert directory == Path(os.environ["PGHOST"]) and directory.stat().st_mode & 0o077 == 0
    assert engine.url.database == os.environ["PGDATABASE"] and not Path(".env").exists()
    socket = directory / "control.sock"
    assert not socket.exists()

    company, author, reviewer, director = await seed_control(db, browser=True)
    payment = await db.scalar(select(Payment.id).where(
        Payment.company_id == company.id, Payment.number == "PAY-20"))
    assert payment
    expected = [("submit", author.id), ("approve", reviewer.id), ("allow", director.id)]
    cid = company.id
    await db.rollback()
    server = uvicorn.Server(uvicorn.Config(app, uds=str(socket), access_log=False, log_level="warning"))
    handle = asyncio.create_task(server.serve())
    proc = None
    try:
        for _ in range(100):
            if server.started:
                break
            await asyncio.sleep(.05)
        assert server.started
        env = {k: os.environ[k] for k in ("PATH", "HOME", "LC_ALL", "NODE_PATH", "ERP_TEST_CHROMIUM", "ERP_TEST_CONTROL_PREVIEW")
               if k in os.environ}
        js = Path(__file__).with_suffix(".cjs")
        proc = await asyncio.create_subprocess_exec(
            "node", str(js), str(socket), str(cid), env=env)
        assert await asyncio.wait_for(proc.wait(), timeout=120) == 0
        entries = select(ControlEvent.action, ControlEvent.actor_id).where(
            ControlEvent.company_id == cid, ControlEvent.kind == "payment",
            ControlEvent.target_id == payment).order_by(ControlEvent.id)
        assert (await db.execute(entries)).all() == expected
        assert await db.scalar(select(Payment.status).where(Payment.id == payment)) == "draft"
    finally:
        if proc and proc.returncode is None:
            proc.terminate()
            await proc.wait()
        server.should_exit = True
        await handle

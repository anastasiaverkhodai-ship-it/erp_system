"""Private PostgreSQL and Unix socket only. Notification delivery stays queued."""
import asyncio
import base64
import json
import os
from pathlib import Path

import pytest
import uvicorn
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from cryptography.hazmat.primitives.serialization import Encoding, NoEncryption, PrivateFormat, PublicFormat
from sqlalchemy import select

from exchange_fixtures import (_profit_runtime, _management_runtime, _treasury_runtime, _fx_runtime,
                               _reports_runtime, _control_runtime, _exchange_runtime, exchange_db)
from test_exchange_postgresql import seed_exchange

from app.core.database import engine
from app.main import app
from app.models.counterparty import Counterparty
from app.models.exchange import ExchangeEvent, ExchangeFile
from app.models.journal_entry import JournalEntry


@pytest.mark.asyncio
async def test_exchange_panel(exchange_db, monkeypatch):
    db = exchange_db
    assert engine.url == db.bind.url
    directory = Path(engine.url.query["host"])
    assert directory == Path(os.environ["PGHOST"]) and directory.stat().st_mode & 0o077 == 0
    assert engine.url.database == os.environ["PGDATABASE"] and not Path(".env").exists()
    socket = directory / "exchange.sock"
    assert not socket.exists()

    company, actor = await seed_exchange(db, browser=True)
    cid, uid = company.id, actor.id
    await db.commit()
    # Test partner signs only in the isolated Node harness, outside both ERP and the page.
    key = Ed25519PrivateKey.generate()
    public = key.public_key().public_bytes(Encoding.Raw, PublicFormat.Raw)
    config = {str(cid): {
        "webhook": {"label": "Тестовий канал", "url": "https://example.test/events", "secret": "test-only-" + "x"*32},
        "keys": {"demo": {"label": "Тестовий партнер", "public": base64.b64encode(public).decode("ascii")}},
    }}
    monkeypatch.setenv("ERP_EXCHANGE_CONFIG", json.dumps(config))
    files = select(ExchangeFile.id).where(ExchangeFile.company_id == cid)
    journals = select(JournalEntry.id).where(JournalEntry.company_id == cid).order_by(JournalEntry.id)
    previous = set((await db.scalars(files)).all())
    before = (await db.scalars(journals)).all()
    assert len(previous) == 1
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
        env = {k: os.environ[k] for k in ("PATH", "HOME", "LC_ALL", "NODE_PATH", "ERP_TEST_CHROMIUM", "ERP_TEST_EXCHANGE_PREVIEW")
               if k in os.environ}
        js = Path(__file__).with_suffix(".cjs")
        proc = await asyncio.create_subprocess_exec(
            "node", str(js), str(socket), str(cid), env=env, stdin=asyncio.subprocess.PIPE)
        await asyncio.wait_for(proc.communicate(
            key.private_bytes(Encoding.DER, PrivateFormat.PKCS8, NoEncryption())), timeout=120)
        assert proc.returncode == 0
        added = set((await db.scalars(files)).all()) - previous
        assert len(added) == 3
        pending = (await db.execute(select(ExchangeEvent.file_id, ExchangeEvent.actor_id, ExchangeEvent.channel).where(
            ExchangeEvent.company_id == cid, ExchangeEvent.action == "pending"))).one()
        assert pending.file_id in added and pending.actor_id == uid and pending.channel == "webhook"
        assert await db.scalar(select(Counterparty.id).where(Counterparty.company_id == cid,
                                    Counterparty.edrpou == "00042042"))
        assert (await db.scalars(journals)).all() == before
    finally:
        if proc and proc.returncode is None:
            proc.terminate()
            await proc.wait()
        server.should_exit = True
        await handle

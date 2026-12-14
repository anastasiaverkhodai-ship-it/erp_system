"""Opt-in Playwright test. Start only in the private socket harness with the isolated role."""
import asyncio
from datetime import date
import os
from pathlib import Path

import pytest
import uvicorn
from sqlalchemy import select

from profit_tax_fixtures import _profit_runtime, profit_db
from test_profit_tax_ledger_postgresql import _open_month, post_pair, seed_profit_company
from test_profit_tax_postgresql import rights, READ
from app.core.database import engine
from app.core.security import hash_password
from app.main import app
from app.models.company import Company
from app.models.profit_tax import ProfitTaxDraft
from app.models.user import User


@pytest.mark.asyncio
async def test_profit_browser(profit_db):
    db = profit_db
    assert engine.url == db.bind.url
    directory = Path(engine.url.query["host"])
    assert directory == Path(os.environ["PGHOST"]) and directory.stat().st_mode & 0o077 == 0
    assert engine.url.database == os.environ["PGDATABASE"] and not Path(".env").exists()
    socket = directory / "profit.sock"
    assert not socket.exists()

    company = Company(name="Тестове підприємство")
    actor = User(email="synthetic@example.com", password_hash=hash_password("synthetic"),
                 first_name="Тест", last_name="Бухгалтер", is_active=True)
    db.add_all((company, actor))
    await db.flush()
    await rights(db, company, actor)
    for m in range(1, 13):
        await _open_month(db, company.id, date(2026, m, 1))
    other, _ = await seed_profit_company(db)
    await rights(db, other, actor, (READ,))
    await post_pair(db, company.id, actor.id, date(2026, 2, 28), "361", "702", "1000000.00")
    await post_pair(db, company.id, actor.id, date(2026, 3, 31), "92", "631", "700000.00")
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
        env = {k: os.environ[k] for k in ("PATH", "HOME", "LC_ALL", "NODE_PATH", "ERP_TEST_CHROMIUM")
               if k in os.environ}
        js = Path(__file__).with_suffix(".cjs")
        proc = await asyncio.create_subprocess_exec(
            "node", str(js), str(socket), str(company.id), str(other.id), env=env)
        assert await asyncio.wait_for(proc.wait(), timeout=150) == 0
        rows = (await db.scalars(select(ProfitTaxDraft).where(
            ProfitTaxDraft.company_id.in_([company.id, other.id])
        ).order_by(ProfitTaxDraft.revision))).all()
        assert len(rows) == 2 and all(d.company_id == company.id for d in rows)
        assert [d.payload["indicators"]["19"] for d in rows] == ["54126", "54000"]
        assert all(d.payload["official_generation"] == "BLOCKED" for d in rows)
    finally:
        if proc and proc.returncode is None:
            proc.terminate()
            await proc.wait()
        server.should_exit = True
        await handle

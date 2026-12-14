"""Only the private PostgreSQL cluster and disposable Unix socket may be used here."""
import asyncio
import os
from pathlib import Path

import pytest
import uvicorn
from sqlalchemy import select

from management_fixtures import _profit_runtime, _management_runtime, management_db
from test_management_postgresql import FULL, READ
from test_management_sales_postgresql import DAY, _sale
from test_profit_tax_postgresql import rights
from test_profit_tax_ledger_postgresql import post_pair, seed_profit_company

from app.core.database import engine
from app.core.security import hash_password
from app.main import app
from app.models.company import Company
from app.models.department import Department
from app.models.management import ManagementReport
from app.models.user import User


@pytest.mark.asyncio
async def test_management_panel(management_db):
    db = management_db
    assert engine.url == db.bind.url
    directory = Path(engine.url.query["host"])
    assert directory == Path(os.environ["PGHOST"]) and directory.stat().st_mode & 0o077 == 0
    assert engine.url.database == os.environ["PGDATABASE"] and not Path(".env").exists()
    socket = directory / "mgmt.sock"
    assert not socket.exists()

    company = Company(name="Тестова крамниця")
    actor = User(email="management@example.com", password_hash=hash_password("test-only-management"),
                 first_name="Тест", last_name="Керівник", is_active=True)
    db.add_all((company, actor))
    await db.flush()
    await rights(db, company, actor, FULL)
    unit = Department(company_id=company.id, created_by=actor.id, code="DEP", name="Роздріб")
    db.add(unit)
    other, _ = await seed_profit_company(db)
    await rights(db, other, actor, READ)
    await _sale(db, company, actor, vat=True)
    await post_pair(db, company.id, actor.id, DAY, "92", "631", "10.01")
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
        env = {k: os.environ[k] for k in ("PATH", "HOME", "LC_ALL", "NODE_PATH", "ERP_TEST_CHROMIUM", "ERP_TEST_PANEL_PREVIEW")
               if k in os.environ}
        js = Path(__file__).with_suffix(".cjs")
        proc = await asyncio.create_subprocess_exec(
            "node", str(js), str(socket), str(company.id), str(other.id), str(unit.id), env=env)
        assert await asyncio.wait_for(proc.wait(), timeout=120) == 0
        row = (await db.scalars(select(ManagementReport).where(
            ManagementReport.company_id.in_([company.id, other.id])))).one()
        assert row.company_id == company.id and row.include_departments
        assert row.payload["totals"]["net_profit"] == "29.99"
        assert row.payload["totals"]["contribution"] == "40.00"
    finally:
        if proc and proc.returncode is None:
            proc.terminate()
            await proc.wait()
        server.should_exit = True
        await handle

"""Only the private PostgreSQL cluster and disposable Unix socket may be used here."""
import asyncio
import os
from datetime import date
from pathlib import Path

import pytest
import uvicorn
from sqlalchemy import select

from budget_fixtures import _profit_runtime, _management_runtime, _budget_runtime, budget_db
from test_budget_postgresql import FULL, READ
from test_profit_tax_postgresql import rights
from test_profit_tax_ledger_postgresql import post_pair, seed_profit_company

from app.core.database import engine
from app.core.security import hash_password
from app.main import app
from app.models.company import Company
from app.models.budget import BudgetPlan
from app.models.user import User


@pytest.mark.asyncio
async def test_budget_panel(budget_db):
    db = budget_db
    assert engine.url == db.bind.url
    directory = Path(engine.url.query["host"])
    assert directory == Path(os.environ["PGHOST"]) and directory.stat().st_mode & 0o077 == 0
    assert engine.url.database == os.environ["PGDATABASE"] and not Path(".env").exists()
    socket = directory / "budget.sock"
    assert not socket.exists()

    company = Company(name="Тестова крамниця")
    actor = User(email="budget@example.com", password_hash=hash_password("test-only-budget"),
                 first_name="Тест", last_name="Керівник", is_active=True)
    db.add_all((company, actor))
    await db.flush()
    await rights(db, company, actor, FULL)
    other, _ = await seed_profit_company(db)
    await rights(db, other, actor, READ)
    for debit, credit, amount in [
        ("361", "702", "276000.00"), ("702", "641", "46000.00"),
        ("281", "631", "113000.00"), ("92", "661", "60000.00"),
        ("93", "631", "20000.00"), ("152", "631", "17500.00"),
        ("311", "361", "222000.25"), ("631", "311", "212000.26"),
    ]:
        await post_pair(db, company.id, actor.id, date(2026, 1, 21), debit, credit, amount)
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
        env = {k: os.environ[k] for k in ("PATH", "HOME", "LC_ALL", "NODE_PATH", "ERP_TEST_CHROMIUM", "ERP_TEST_BUDGET_PREVIEW")
               if k in os.environ}
        js = Path(__file__).with_suffix(".cjs")
        proc = await asyncio.create_subprocess_exec(
            "node", str(js), str(socket), str(company.id), str(other.id), env=env)
        assert await asyncio.wait_for(proc.wait(), timeout=120) == 0
        plans = (await db.scalars(select(BudgetPlan).where(
            BudgetPlan.company_id.in_([company.id, other.id])).order_by(BudgetPlan.id))).all()
        assert len(plans) == 3 and all(p.company_id == company.id for p in plans)
        assert [p.payload["months"][0]["sales"] for p in plans] == ["210000.00", "215000.01", "215000.01"]
        assert [p.revision for p in plans] == [1, 2, 1]
        assert plans[1].replaces_id == plans[0].id and plans[2].derived_from_id == plans[1].id
    finally:
        if proc and proc.returncode is None:
            proc.terminate()
            await proc.wait()
        server.should_exit = True
        await handle

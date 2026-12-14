"""Opt-in Playwright test. Start only in the private socket harness with the isolated role."""
import asyncio
from calendar import monthrange
from datetime import date
import os
from unittest.mock import patch
from pathlib import Path

import pytest
import uvicorn
from sqlalchemy import select

from profit_tax_fixtures import _profit_runtime, profit_db
from test_profit_tax_ledger_postgresql import _account, _open_month, post_pair, seed_profit_company
from test_profit_tax_postgresql import rights, READ, RIGHTS
from test_profit_tax_depreciation_postgresql import _fixture, _commission, _charge
from app.core.database import engine
from app.core.security import hash_password
from app.main import app
from app.models.company import Company
from app.models.profit_tax import ProfitTaxDraft, ProfitTaxPosting
from app.models.user import User
from app.services.fixed_asset_depreciation_service import FixedAssetDepreciationError


class YearEnd(date):
    """The example assumes the corporate books are prepared on 31 December."""
    @classmethod
    def today(cls):
        return date(2026, 12, 31)


@pytest.mark.asyncio
async def test_profit_browser(profit_db, monkeypatch):
    # Annual copies are premature on the date of the acceptance run.
    monkeypatch.setattr("app.services.profit_tax_xml._today", lambda: date(2026, 12, 14))
    db = profit_db
    assert engine.url == db.bind.url
    directory = Path(engine.url.query["host"])
    assert directory == Path(os.environ["PGHOST"]) and directory.stat().st_mode & 0o077 == 0
    assert engine.url.database == os.environ["PGDATABASE"] and not Path(".env").exists()
    socket = directory / "profit.sock"
    assert not socket.exists()

    company = Company(name="Тестове підприємство", edrpou="87654321")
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
    asset, _, _ = await _fixture(db, tenant=(company, actor))
    await _commission(db, asset, actor)
    with (patch("app.services.fixed_asset_depreciation_service.date", YearEnd),
          patch("app.services.fixed_asset_lifecycle_guard.date", YearEnd)):
        for m in range(2, 13):
            await _charge(db, asset, actor, date(2026, m, monthrange(2026, m)[1]))
        # The production guard is still exercised on the simulated clock.
        async with db.begin_nested() as future:
            with pytest.raises(FixedAssetDepreciationError, match="cannot be in the future"):
                await _charge(db, asset, actor, date(2027, 1, 31))
            await future.rollback()
    quarter = Company(name="Тестове квартальне підприємство", edrpou="12345678")
    db.add(quarter)
    await db.flush()
    await rights(db, quarter, actor, (*RIGHTS, "journal_entries.create", "journal_entries.reverse"))
    for m in range(1, 4):
        await _open_month(db, quarter.id, date(2026, m, 1))
    for code in ("98", "641"):
        await _account(db, quarter.id, code)
    await post_pair(db, quarter.id, actor.id, date(2026, 3, 31), "361", "702", "100000.00")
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
            "node", str(js), str(socket), str(company.id), str(other.id), str(asset.id), "4", str(quarter.id), env=env)
        assert await asyncio.wait_for(proc.wait(), timeout=150) == 0
        rows = (await db.scalars(select(ProfitTaxDraft).where(
            ProfitTaxDraft.company_id.in_([company.id, other.id])
        ).order_by(ProfitTaxDraft.revision))).all()
        links = (await db.scalars(select(ProfitTaxPosting).where(
            ProfitTaxPosting.company_id.in_([company.id, other.id, quarter.id])
        ).order_by(ProfitTaxPosting.id))).all()
        assert len(links) == 2 and all(r.company_id == quarter.id for r in links)
        assert links[0].journal_id and links[0].reversal_id is None
        assert links[1].journal_id and links[1].reversal_id
        assert len(rows) == 2 and all(d.company_id == company.id for d in rows)
        assert [d.payload["indicators"]["19"] for d in rows] == ["50166", "47400"]
        assert rows[0].payload["am"]["a17"]["tax"] == "22000"
        assert rows[1].payload["am"] is None
        assert all(d.payload["official_generation"] == "BLOCKED" for d in rows)
    finally:
        if proc and proc.returncode is None:
            proc.terminate()
            await proc.wait()
        server.should_exit = True
        await handle

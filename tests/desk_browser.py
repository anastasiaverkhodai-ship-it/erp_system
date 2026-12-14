"""Only localhost-equivalent private Unix sockets. No credentials in the persisted page."""
import asyncio
import os
from pathlib import Path

import pytest
import uvicorn
from sqlalchemy import select

from app.core.database import engine
from app.main import app
from app.models.company import Company
from app.models.counterparty import Counterparty
from app.models.journal_entry import JournalEntry
from app.models.trade_document import TradeDocument

from desk_fixtures import (_profit_runtime, _management_runtime, _treasury_runtime, _fx_runtime,
                           _reports_runtime, _control_runtime, _exchange_runtime, _desk_runtime, desk_db)
from desk_sample import seed_money
from test_profit_tax_postgresql import rights


@pytest.mark.asyncio
async def test_workspace(desk_db):
    db = desk_db
    assert engine.url == db.bind.url
    directory = Path(engine.url.query["host"])
    assert directory == Path(os.environ["PGHOST"]) and directory.stat().st_mode & 0o077 == 0
    assert engine.url.database == os.environ["PGDATABASE"] and not Path(".env").exists()
    socket = directory / "desk.sock"
    assert not socket.exists()
    grants = set("""
        companies.read companies.update users.read users.create
        payments.read payments.manage bank_accounts.read cash_desks.read cash_desks.manage
        counterparties.read counterparties.create trade_documents.read trade_documents.create
        products.read products.create contracts.read documents.read documents.create
        warehouse.read warehouse.create accounts.read journal_entries.read journal_entries.create
        reports.read employees.read employees.manage accounting.periods.read
    """.split())
    from app.core.security import hash_password
    from app.models.user import User
    from app.models.role import Role
    from app.models.user_company_role import UserCompanyRole
    from app.models.user_company import user_companies
    from app.models.permission import Permission
    from app.models.rbac import role_permissions
    c = Company(name="ТОВ «Липа»")
    limited = Company(name="Тестова філія")
    u = User(first_name="Олена", last_name="Мельник", email="desk@example.com", is_active=True,
             password_hash=hash_password("only-for-private-test"))
    role = Role(name="Бухгалтер")
    db.add_all([c,u,role,limited])
    await db.flush()
    await db.execute(user_companies.insert().values(company_id=c.id,user_id=u.id))
    for name in sorted(grants):
        item = await db.scalar(select(Permission).where(Permission.name==name))
        if not item:
            item = Permission(name=name)
            db.add(item)
            await db.flush()
        await db.execute(role_permissions.insert().values(role_id=role.id,permission_id=item.id))
    db.add(UserCompanyRole(user_id=u.id,company_id=c.id,role_id=role.id,is_active=True))
    await rights(db,limited,u,{"counterparties.read"})
    incoming, outgoing = await seed_money(db,c,u)
    await db.commit()
    cid,second=c.id,limited.id
    query=select(JournalEntry.id).where(JournalEntry.company_id==cid).order_by(JournalEntry.id)
    previous = (await db.scalars(query)).all()
    assert len(previous)==14
    await db.rollback()
    server = uvicorn.Server(uvicorn.Config(app, uds=str(socket), access_log=False, log_level="warning"))
    handle = asyncio.create_task(server.serve())
    proc = None
    try:
        for _ in range(120):
            if server.started:
                break
            await asyncio.sleep(.05)
        assert server.started
        env={k:os.environ[k] for k in ("PATH","HOME","LC_ALL","NODE_PATH","ERP_TEST_CHROMIUM","ERP_TEST_DESK_PREVIEW")
             if k in os.environ}
        js=Path(__file__).with_suffix(".cjs")
        proc=await asyncio.create_subprocess_exec("node",str(js),str(socket),str(cid),str(second),
                                                  str(incoming),str(outgoing),env=env)
        await asyncio.wait_for(proc.communicate(),timeout=145)
        assert proc.returncode==0
        assert list((await db.scalars(query)).all()) == list(previous)
        assert (await db.scalars(select(Counterparty.company_id).where(
            Counterparty.name=="Клен Тест",Counterparty.company_id.in_([cid,second])))).all()==[cid]
        assert dict((await db.execute(select(TradeDocument.number,TradeDocument.status)
                    .where(TradeDocument.company_id==cid))).all())=={"ЗМ-2201":"draft","РХ-2202":"draft"}
        assert (await db.scalar(select(Company.name).where(Company.id==cid)))=="ТОВ «Липа Плюс»"
    finally:
        if proc and proc.returncode is None:
            proc.terminate()
            await proc.wait()
        server.should_exit=True
        await handle

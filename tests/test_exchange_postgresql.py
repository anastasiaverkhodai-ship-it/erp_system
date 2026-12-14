"""Private, fully migrated PostgreSQL. All users, signatures and destinations are synthetic."""
import asyncio
from base64 import b64encode
import json
from pathlib import Path
from uuid import uuid4

import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat
from sqlalchemy import select, text, func
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import async_sessionmaker

from exchange_fixtures import (_profit_runtime, _management_runtime, _treasury_runtime, _fx_runtime,
                               _reports_runtime, _control_runtime, _exchange_runtime, exchange_db)
from test_profit_tax_postgresql import api, rights
from test_profit_tax_ledger_postgresql import seed_profit_company
from app.core.security import hash_password
from app.models.counterparty import Counterparty
from app.models.exchange import ExchangeEvent as Event, ExchangeFile as File
from app.services.exchange import WRITE, ADMIN
from app.services.exchange_documents import canonical, digest

pytestmark = pytest.mark.asyncio
FULL = set().union(*WRITE.values(), {"reports.read","journal_entries.read",ADMIN})


def url(c, path):
    return f"https://example.test/api/v1/companies/{c.id}/exchange/{path}"


async def seed_exchange(db, browser=False, grants=FULL):
    from app.models.company import Company
    from app.models.user import User
    actor = User(email="exchange.author@example.com" if browser else uuid4().hex+"@example.invalid",
                 password_hash=hash_password("test-only-exchange") if browser else "SYNTHETIC",
                 first_name="Тест", last_name="Бухгалтер", is_active=True)
    db.add(actor)
    await db.flush()
    company = Company(name="ТОВ «Липа» · тестове підприємство", edrpou=f"{71000000+actor.id:08d}")
    db.add(company)
    await db.flush()
    await rights(db, company, actor, grants)
    party = Counterparty(company_id=company.id, name="ТОВ «Липа»", edrpou="00442211", counterparty_type="both")
    db.add(party)
    await db.commit()
    if browser:
        async with api(db,company,actor) as client:
            response = await client.post(url(company,"files"), json=dict(
                kind="counterparty",flow="export",target_id=party.id,request_key=uuid4().hex))
            assert response.status_code == 200, response.text[:150]
    return company, actor


async def test_runtime_permissions(exchange_db):
    sql = (Path(__file__).resolve().parents[1]/"scripts/check_exchange_access.sql").read_text()
    assert not (await exchange_db.execute(text(sql))).all()


def enc(raw):
    return b64encode(raw).decode()


async def setup(db, monkeypatch, channel="webhook"):
    c,u = await seed_exchange(db)
    private = Ed25519PrivateKey.generate()
    public = enc(private.public_key().public_bytes(Encoding.Raw, PublicFormat.Raw))
    cfg = {str(c.id): {
        "keys":{"demo":{"public":public,"label":"Перевірка"}},
        channel:{"url":"https://example.test/event", "label":"Партнер", "secret":"test-only-"+"x"*32}}}
    monkeypatch.setenv("ERP_EXCHANGE_CONFIG", json.dumps(cfg))
    partner = await db.scalar(select(Counterparty.id).where(Counterparty.company_id == c.id))
    body = dict(flow="export", kind="counterparty", target_id=partner, request_key=uuid4().hex)
    async with api(db,c,u) as client:
        item = await post(client,c,"files",body)
        assert item == await post(client,c,"files",body)
        await post(client,c,"files",dict(body,target_id=partner+1),409)
    return c,u,item,private,cfg


async def post(client, c, path, body, expected=200):
    response = await client.post(url(c,path), json=body)
    assert response.status_code == expected, (response.status_code,response.text[:193])
    return response.json()


async def test_signature_receipt_tampering_replay_and_rotation(exchange_db,monkeypatch):
    db = exchange_db
    c,u,item,key,cfg = await setup(db,monkeypatch)
    fid = item["id"]
    async with api(db,c,u) as client:
        message = (await client.get(url(c,f"files/{fid}/challenge"))).content
        assert json.loads(message)["sha256"] == digest((await client.get(url(c,f"files/{fid}/download"))).content)
        verify = dict(file_id=fid,key_id="demo",signature=enc(key.sign(message)),request_key=uuid4().hex)
        await post(client,c,"verify",dict(verify,key_id="missing"),409)
        await post(client,c,"verify",dict(verify,signature=enc(key.sign(message+b"x"))),409)
        await post(client,c,"verify",dict(verify,private="not-allowed"),422)
        for _ in range(2):
            signed = await post(client,c,"verify",verify)
            assert signed["verified"] and signed["key_ids"] == ["demo"]
        assert await db.scalar(select(func.count()).select_from(Event).where(Event.file_id==fid)) == 1
        receipt = dict(format="erp.receipt.v1",key_id="demo",state="received",receipt_id=uuid4().hex)
        receipt["signature"] = enc(key.sign(canonical(dict(receipt,source=json.loads(message)))))
        request = dict(kind="receipt",flow="import",target_id=fid,request_key=uuid4().hex,content=enc(canonical(receipt)))
        bad = dict(receipt,state="rejected")
        await post(client,c,"files",dict(request,content=enc(canonical(bad))),409)
        response = await post(client,c,"files",request)
        assert response["receipt_state"] == "received"
        await post(client,c,"files",dict(request,request_key=uuid4().hex,content=enc(json.dumps(receipt).encode())),409)
        cfg[str(c.id)]["keys"].clear()
        monkeypatch.setenv("ERP_EXCHANGE_CONFIG",json.dumps(cfg))
        status = (await client.get(url(c,"status"))).json()
        assert not status["official"] and not any(x["verified"] for x in status["files"])
        assert "test-only" not in json.dumps(status)
        await post(client,c,"verify",verify,409)


async def test_isolation_and_access_after_source_right_loss(exchange_db,monkeypatch):
    db = exchange_db
    c,u,item,key,_ = await setup(db,monkeypatch)
    other,_ = await seed_exchange(db)
    _,limited = await seed_profit_company(db)
    await rights(db,c,limited,{"journal_entries.read","reports.read",ADMIN})
    await db.commit()
    fid = item["id"]
    async with api(db,c,u) as client:
        message = (await client.get(url(c,f"files/{fid}/challenge"))).json()
        receipt = dict(format="erp.receipt.v1",key_id="demo",state="rejected",receipt_id=uuid4().hex)
        receipt["signature"] = enc(key.sign(canonical(dict(receipt,source=message))))
        record = await post(client,c,"files",dict(kind="receipt",flow="import",target_id=fid,
                              request_key=uuid4().hex,content=enc(canonical(receipt))))
        assert (await client.get(url(other,"status"))).status_code == 403
    async with api(db,c,limited) as client:
        assert (await client.get(url(c,"status"))).json()["files"] == []
        for f in (fid,record["id"]):
            assert (await client.get(url(c,f"files/{f}/download"))).status_code == 403
            assert (await client.get(url(c,f"files/{f}/challenge"))).status_code == 403
        await post(client,c,"send",dict(file_id=fid,channel="webhook",request_key=uuid4().hex),403)


async def queue(db,monkeypatch,channel="webhook"):
    c,u,item,_,cfg = await setup(db,monkeypatch,channel)
    async with api(db,c,u) as client:
        request = dict(file_id=item["id"],channel=channel,request_key=uuid4().hex)
        await post(client,c,"send",dict(request,url="https://example.test"),422)
        event = await post(client,c,"send",request)
        assert event["status"]=="pending" and event==await post(client,c,"send",request)
        await post(client,c,"send",dict(request,request_key=uuid4().hex),409)
    return c,u,item,cfg


class Capture:
    def __init__(self, failures=()):
        self.messages = []
        self.failures = list(failures)

    def __call__(self, channel, config):
        return self

    async def publish(self, *, message):
        self.messages.append(message)
        if self.failures:
            raise self.failures.pop(0)


async def work(db,c,probe):
    from app.services.exchange_worker import run_one
    return await run_one(async_sessionmaker(db.bind,expire_on_commit=False),probe,company_id=c.id)


async def events(db,c):
    return list(await db.scalars(select(Event).where(Event.company_id==c.id).order_by(Event.id)))


async def test_delivery_race_safe_replay_and_manual_retry(exchange_db,monkeypatch):
    from app.services.exchange_transport import DeliveryFailure
    db = exchange_db
    c,u,item,_ = await queue(db,monkeypatch)
    capture = Capture([DeliveryFailure("remote_busy")])
    result = await asyncio.gather(work(db,c,capture),work(db,c,capture))
    assert "failed" in result and len(capture.messages)==1
    assert await work(db,c,capture) is None
    async with api(db,c,u) as client:
        delivery, = (await client.get(url(c,"status"))).json()["deliveries"]
        assert delivery["can_retry"] and delivery["attempts"]==1 and delivery["next_at"]
        request = dict(delivery_id=delivery["id"],request_key=uuid4().hex)
        for _ in range(2):
            assert (await post(client,c,"retry",request))["status"] == "pending"
        await post(client,c,"retry",dict(request,request_key=uuid4().hex),409)
    assert await work(db,c,capture) == "sent"
    assert await work(db,c,capture) is None
    a,b = capture.messages
    assert a.payload==b.payload and a.event_id==b.event_id and a.attempt_number==1 and b.attempt_number==2
    assert set(json.loads(a.payload))=={"company_id","file_id","event_id","event","kind"}
    order = ["pending","processing","failed","pending","processing","sent"]
    assert [r.action for r in await events(db,c)] == order
    async with api(db,c,u) as client:
        history = (await client.get(url(c,"status"))).json()["files"][0]["history"]
        assert [r["status"] for r in history] == order[::-1]


async def test_backoff_bound_and_automatic_retry(exchange_db,monkeypatch):
    from app.services import exchange_worker as worker
    from app.services.exchange_transport import DeliveryFailure
    db = exchange_db
    c,u,item,_ = await queue(db,monkeypatch,"api")
    assert worker.DELAYS==(60,300,1800)
    monkeypatch.setattr(worker,"DELAYS",(0.001,0.001,0.001))
    probe = Capture([DeliveryFailure("unavailable") for _ in range(4)])
    for outcome in ("failed","failed","failed","exhausted"):
        assert await work(db,c,probe)==outcome
    assert await work(db,c,probe) is None
    final = (await events(db,c))[-1]
    assert final.attempts==4 and not final.next_at
    async with api(db,c,u) as client:
        await post(client,c,"retry",dict(delivery_id=final.id,request_key=uuid4().hex),409)


@pytest.mark.parametrize("reason",["route","actor","crash","uncertain","refused"])
async def test_never_redirect_or_blindly_redeliver(exchange_db, monkeypatch, reason):
    from app.services import exchange_worker as worker
    from app.services.exchange_transport import DeliveryFailure
    db = exchange_db
    c,u,item,cfg = await queue(db,monkeypatch)
    probe = Capture()
    if reason=="route":
        cfg[str(c.id)]["webhook"]["url"]="https://example.test/other"
        monkeypatch.setenv("ERP_EXCHANGE_CONFIG", json.dumps(cfg))
    elif reason=="actor":
        await db.execute(text("UPDATE user_company_roles SET is_active=false WHERE company_id=:c AND user_id=:u"),
                         dict(c=c.id,u=u.id))
        await db.commit()
    elif reason=="crash":
        monkeypatch.setattr(worker,"LEASE",0.001)
        async with async_sessionmaker(db.bind).begin() as conn:
            assert isinstance(await worker._claim(conn,c.id),worker.Job)
    elif reason=="uncertain":
        probe.failures.append(TimeoutError("redact this"))
    else:
        probe.failures.append(DeliveryFailure("remote_refused", permanent=True))
    assert await work(db,c,probe) == ("unknown" if reason in ("crash","uncertain") else "exhausted")
    assert await work(db,c,probe) is None
    assert len(probe.messages)==int(reason in ("uncertain","refused"))
    assert "redact" not in (await events(db,c))[-1].error


@pytest.mark.parametrize("table",["exchange_files","exchange_events"])
async def test_raw_mutation_blocked(exchange_db,table):
    db = exchange_db
    for cmd in ("DELETE FROM "+table,"TRUNCATE "+table):
        with pytest.raises(DBAPIError) as err:
            async with db.begin_nested():
                await db.execute(text(cmd))
        assert err.value.orig.sqlstate=="42501"



async def test_edi_signer_must_match_counterparty(exchange_db, monkeypatch):
    db = exchange_db
    c,u,item,key,cfg = await setup(db,monkeypatch)
    raw = canonical(dict(format="erp.edi.v1",sender="00678013",recipient=c.edrpou,number="EDI",
        day="2026-03-01", type="order",direction="sale",currency="UAH",
        lines=[dict(name="Тест",sku="Т",quantity="2",unit_price="12.00",vat=None,price_mode=None)]))
    async with api(db,c,u) as client:
        edi = await post(client,c,"files",dict(flow="import",kind="edi",content=enc(raw),request_key=uuid4().hex))
        message = (await client.get(url(c,f"files/{edi['id']}/challenge"))).content
        req = dict(key_id="demo",file_id=edi["id"],signature=enc(key.sign(message)),request_key=uuid4().hex)
        for edrpou,code in (("00442211",409),("00678013",200)):
            cfg[str(c.id)]["keys"]["demo"]["edrpou"] = edrpou
            monkeypatch.setenv("ERP_EXCHANGE_CONFIG",json.dumps(cfg))
            await post(client,c,"verify",req,code)
        assert (await client.get(url(c,"status"))).json()["files"][0]["verified"]


async def test_transport_export_requires_dedicated_provider(exchange_db,monkeypatch):
    from test_exchange_documents_postgresql import _tax_company, _xml, _draft, _config, _write
    import test_exchange_dps as partner
    db = exchange_db
    c,u = await _tax_company(db)
    monkeypatch.setattr(partner,"COMPANY",c.edrpou)
    async with api(db,c,u) as client:
        draft = await _draft(client, await _config(client))
        raw = await _xml(client,c,draft,day="2026-04-15",edition="29",forms={"J0100129"})
        row = await _write(client,c,kind="tax",raw=raw)
        request, key, *_ = partner._provider(raw)
        body, public = request.model_dump(), enc(partner._public(key))
        endpoint = f"files/{row['id']}/dps/export"
        await post(client,c,endpoint,body,409)
        monkeypatch.setenv("ERP_DPS_ATTESTATION_KEYS",json.dumps({str(c.id):{request.key_id:public}}))
        monkeypatch.setenv("ERP_EXCHANGE_CONFIG",json.dumps({str(c.id):{
            "keys":{"same":{"public":public,"label":"Звичайний ключ"}}}}))
        await post(client,c,endpoint,body,409)
        monkeypatch.delenv("ERP_EXCHANGE_CONFIG")
        await post(client,c,endpoint,dict(body,signature=enc(key.sign(b"wrong"))),409)
        response = await client.post(url(c,endpoint),json=body)
        assert response.status_code == 200 and response.headers["X-ERP-Filing-Status"] == "BLOCKED"
        assert response.json() == body["objects"] and response.headers["Cache-Control"] == "no-store"
        assert not await db.scalar(select(Event.id).where(Event.file_id==row["id"]))



async def test_two_identical_requests_produce_one_party_and_one_file(exchange_db):
    db = exchange_db
    c,u = await seed_exchange(db)
    packet = dict(format="erp.exchange.v1",kind="counterparty",
                  data=dict(name="Тест ідемпотентності",edrpou="00424344"))
    body = dict(kind="counterparty",flow="import",request_key=uuid4().hex,content=enc(canonical(packet)))
    async with api(db,c,u) as client:
        records = await asyncio.gather(post(client,c,"files",body),post(client,c,"files",body))
        assert records[0]==records[1]
    assert await db.scalar(select(func.count()).select_from(Counterparty).where(
        Counterparty.company_id == c.id, Counterparty.edrpou == "00424344")) == 1
    assert await db.scalar(select(func.count()).select_from(File).where(File.company_id == c.id)) == 1

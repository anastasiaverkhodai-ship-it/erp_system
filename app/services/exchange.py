"""Exchange files stay inside the company. External routes carry notifications only."""
from datetime import datetime, timezone

from sqlalchemy import or_, select
from sqlalchemy.orm import undefer
from starlette.concurrency import run_in_threadpool

from app.models.exchange import ExchangeEvent as Event, ExchangeFile as File
from app.services import exchange_data as data, exchange_documents as docs
from app.services.exchange_documents import valid, digest, canonical
from app.services.exchange_transport import config, destination
from app.services.management_analysis import ManagementError

ADMIN = "companies.update"
READ = dict(data.READ, tax=("journal_entries.approve",), edi=data.READ["trade"], receipt=(ADMIN,))
WRITE = dict(data.WRITE, tax=READ["tax"], edi=READ["edi"], receipt=READ["receipt"])
EXPORT = dict(data.READ, edi=READ["edi"])
ERRORS = {
    "remote_busy":"Сервіс перевантажено", "remote_refused":"Сервіс відхилив запит",
    "mail_refused":"Пошта відхилила повідомлення", "unavailable":"Немає з’єднання",
    "unconfirmed":"Звірте отримання перед наступною дією", "changed":"Змінився канал або доступ",
}


def fingerprint(req):
    return digest(canonical(req.model_dump(mode="json")))


async def original(db, access, key, *, content=False):
    q = select(File).where(File.id == key, File.company_id == access.company.id)
    if content:
        q = q.options(undefer(File.content))
    file = await db.scalar(q)
    if file is None:
        raise PermissionError
    access.check(*READ[file.kind])
    if file.kind == "receipt":
        source_kind = await db.scalar(select(File.kind).where(
            File.company_id == file.company_id, File.id == file.target_id, File.kind != "receipt"))
        if not source_kind:
            raise PermissionError
        access.check(*READ[source_kind])
    if content:
        valid(file.sha256 == digest(file.content))
    return file


async def replay(db, access, request, model):
    row = await db.scalar(select(model).where(model.company_id == access.company.id,
                                                model.request_key == request.request_key))
    if row:
        if row.actor_id != access.actor_id:
            raise PermissionError
        valid(row.request_hash == fingerprint(request), "Цей номер запиту вже використано з іншими даними.")
    return row


def partner_matches(file, key, body):
    if file.kind != "edi":
        return True
    expected = docs.load(body)["recipient" if file.flow == "export" else "sender"]
    return expected == key.get("edrpou")


def verified(file, event, keys, body):
    if event.key_id in keys:
        public = keys[event.key_id]["public"]
        if event.destination_hash == digest(public) and partner_matches(file, keys[event.key_id], body):
            try:
                docs.verify(public, event.signature, docs.challenge(file))
                return True
            except ManagementError:
                pass
    return False


async def describe(db, file, keys, *, signatures=None, bodies=None):
    if signatures is None:
        signatures = (await db.scalars(select(Event).where(Event.company_id == file.company_id,
            Event.file_id == file.id, Event.action == "verified"))).all()
    body = None
    if file.kind == "receipt" or (file.kind == "edi" and signatures):
        body = bodies[file.id] if bodies is not None else await db.scalar(select(File.content).where(
            File.id == file.id, File.company_id == file.company_id))
    signers = sorted({e.key_id for e in signatures if verified(file, e, keys, body)})
    state = docs.load(body)["state"] if file.kind == "receipt" else None
    return dict(id=file.id, kind=file.kind, flow=file.flow, target_id=file.target_id, filename=file.filename,
                sha256=file.sha256, size=file.size, actor_id=file.actor_id, created_at=file.created_at,
                verified=bool(signers), key_ids=signers, receipt_state=state)


def describe_event(row, routes):
    route = routes.get(row.channel)
    return dict(id=row.id, file_id=row.file_id, channel=row.channel, status=row.action, attempts=row.attempts,
                created_at=row.created_at, next_at=row.next_at, error=ERRORS.get(row.error),
                can_retry=bool(row.action == "failed" and route and destination(row.channel,route) == row.destination_hash))


def latest(cid=None):
    child = Event.__table__.alias("child")
    q = select(Event).where(Event.channel.is_not(None),
        ~select(child.c.id).where(child.c.previous_id == Event.id).exists())
    return q.where(Event.company_id == cid) if cid else q


async def status(db, access):
    cid = access.company.id
    keys, routes = config(cid)
    can_send = ADMIN in access.rights
    def allowed(rights):
        return [k for k, required in rights.items() if access.rights.issuperset(required)]
    visible = allowed(READ)
    source = File.__table__.alias("source")
    receipts = or_(File.kind != "receipt", File.target_id.in_(select(source.c.id).where(
        source.c.company_id == cid, source.c.kind != "receipt", source.c.kind.in_(visible))))
    files = (await db.scalars(select(File).where(File.company_id == cid, File.kind.in_(visible), receipts)
                              .order_by(File.id.desc()).limit(100))).all()
    signatures = {f.id: [] for f in files}
    for event in await db.scalars(select(Event).where(Event.company_id == cid, Event.action == "verified",
                                                       Event.file_id.in_(list(signatures)))):
        signatures[event.file_id].append(event)
    needed = [f.id for f in files if f.kind == "receipt" or f.kind == "edi" and signatures[f.id]]
    bodies = dict((await db.execute(select(File.id,File.content).where(
        File.company_id == cid, File.id.in_(needed)))).all())
    deliveries = []
    histories = {f.id: [] for f in files}
    if can_send:
        rows = await db.scalars(latest(cid).join(File, File.id == Event.file_id).where(
            File.company_id == cid, File.kind.in_(visible), receipts).order_by(Event.id.desc()).limit(100))
        deliveries = [describe_event(r, routes) for r in rows]
        history = await db.scalars(select(Event).where(Event.company_id == cid,
            Event.channel.is_not(None), Event.file_id.in_(list(histories))).order_by(Event.id.desc()))
        for event in history:
            histories[event.file_id].append(describe_event(event, routes))
    return dict(company_id=cid, company_name=access.company.name, imports=allowed(WRITE), exports=allowed(EXPORT),
        channels=[dict(code=k,label=v["label"]) for k,v in routes.items()] if can_send else [],
        keys=[dict(code=k,label=v["label"]) for k,v in keys.items()], can_send=can_send, official=False,
        files=[dict(await describe(db, f, keys, signatures=signatures[f.id], bodies=bodies),
                    history=histories[f.id]) for f in files], deliveries=deliveries)


async def create(db, access, request):
    kind, flow, target = request.kind, request.flow, request.target_id
    access.check(*READ[kind])
    access.check(*(WRITE if flow == "import" else EXPORT)[kind])
    keys, _ = config(access.company.id)
    existing = await replay(db, access, request, File)
    if existing:
        await original(db, access, existing.id)
        return await describe(db, existing, keys)
    cid = access.company.id
    receipt_ref = None
    if flow == "import":
        raw = docs.decode(request.content)
        duplicate = await db.scalar(select(File.id).where(File.company_id == cid, File.kind == kind,
            File.flow == flow, File.sha256 == digest(raw)))
        valid(not duplicate, "Файл уже завантажено. Перегляньте журнал обміну.")
        if kind == "tax":
            await run_in_threadpool(docs.tax_package, raw, access.company.edrpou)
        elif kind == "edi":
            docs.validate_edi(raw, recipient=access.company.edrpou)
        elif kind == "receipt":
            source = await original(db, access, target, content=True)
            valid(source.flow == "export" or source.kind in ("edi","tax"))
            receipt = docs.read_receipt(source, raw, keys)
            valid(partner_matches(source, keys[receipt.key_id], source.content), "Перевірте ключ партнера.")
            receipt_ref = digest(canonical([receipt.key_id, receipt.receipt_id]))
        else:
            target = await data.import_file(db, access, kind, raw, target, request.request_key)
    elif kind == "edi":
        raw = await docs.export_edi(db, access, target)
    else:
        raw = await data.export_file(db, access, kind, target)
    valid(0 < len(raw) <= docs.MAX_SIZE, "Розмір файла перевищує 640 КіБ.")
    sha = digest(raw)
    ext = "zip" if kind == "tax" else "json"
    row = File(company_id=cid, actor_id=access.actor_id, flow=flow, kind=kind, target_id=target,
        receipt_ref=receipt_ref, content=raw, size=len(raw), sha256=sha, filename=f"{kind}-{sha[:16]}.{ext}",
        request_key=request.request_key, request_hash=fingerprint(request))
    db.add(row)
    await db.flush()
    return await describe(db, row, keys)


async def check_signature(db, access, request):
    file = await original(db, access, request.file_id, content=True)
    keys, _ = config(file.company_id)
    valid(request.key_id in keys, "Перевірте довірений ключ підприємства.")
    valid(partner_matches(file, keys[request.key_id], file.content), "Перевірте ключ партнера.")
    public = keys[request.key_id]["public"]
    signature = docs.decode(request.signature, 64)
    docs.verify(public, signature, docs.challenge(file))
    if not await replay(db, access, request, Event):
        db.add(Event(company_id=file.company_id, file_id=file.id, actor_id=access.actor_id, action="verified",
            key_id=request.key_id, destination_hash=digest(public), signature=signature, attempts=0,
            request_key=request.request_key, request_hash=fingerprint(request)))
        await db.flush()
    return await describe(db, file, keys)


async def enqueue(db, access, request, *, retry=False):
    access.check(ADMIN)
    cid = access.company.id
    _, routes = config(cid)
    existing = await replay(db, access, request, Event)
    if existing:
        await original(db, access, existing.file_id)
        return describe_event(existing, routes)
    if retry:
        prior = await db.scalar(latest(cid).where(Event.id == request.delivery_id))
        valid(prior and prior.action == "failed" and prior.attempts < 4, "Для цієї спроби повтор недоступний.")
        channel, fid = prior.channel, prior.file_id
    else:
        prior = None
        channel, fid = request.channel, request.file_id
    await original(db, access, fid)
    valid(channel in routes, "Канал обміну не налаштовано.")
    endpoint = destination(channel, routes[channel])
    valid(not prior or endpoint == prior.destination_hash, "Реквізити каналу змінилися.")
    row = Event(company_id=cid, file_id=fid, actor_id=access.actor_id, action="pending",
        channel=channel, previous_id=prior.id if prior else None, attempts=prior.attempts if prior else 0,
        next_at=datetime.now(timezone.utc), destination_hash=endpoint,
        request_key=request.request_key, request_hash=fingerprint(request))
    db.add(row)
    await db.flush()
    return describe_event(row, routes)

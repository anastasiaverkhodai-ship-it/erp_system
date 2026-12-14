"""Short claims and independent completion transactions. No transmission inside a DB transaction."""
from dataclasses import dataclass
from datetime import timedelta
from uuid import NAMESPACE_URL, uuid5

from fastapi import HTTPException
from sqlalchemy import func, select, text
from sqlalchemy.exc import DBAPIError

from app.api.v1.management import _access
from app.models.exchange import ExchangeEvent as Event
from app.services.exchange import ADMIN, latest, original
from app.services.exchange_documents import canonical
from app.services.exchange_transport import DeliveryFailure, NotificationPublisher, config, destination
from app.services.management_analysis import ManagementError
from app.services.outbox_publisher import OutboxPublishMessage

DELAYS = (60, 300, 1800)
LEASE = 120


@dataclass(frozen=True)
class Job:
    event: int
    msg: OutboxPublishMessage
    channel: str
    valid: bool
    dest: str


async def _append(db, prior, action, *, error=None, delay=None):
    now = await db.scalar(select(func.statement_timestamp()))
    event = Event(company_id=prior.company_id, file_id=prior.file_id, previous_id=prior.id,
        action=action, channel=prior.channel, destination_hash=prior.destination_hash,
        attempts=prior.attempts+int(action == "processing"), error=error,
        next_at=now+timedelta(seconds=delay) if delay else None)
    db.add(event)
    await db.flush()
    return event


async def _claim(db, company_id):
    # The unique previous_id and channel constraints remain the final race barriers.
    available = latest(company_id).where(Event.action.in_(("pending","failed","processing")),
        Event.next_at <= func.statement_timestamp()).order_by(Event.next_at, Event.id).limit(25)
    for row in (await db.scalars(available)).all():
        if not await db.scalar(text("SELECT pg_try_advisory_xact_lock(21261214, :id)"), {"id":row.id}):
            continue
        if row.action == "processing":
            # Crash or timeout after claim. Delivery may have happened. Never send it again blindly.
            await _append(db, row, "unknown", error="unconfirmed")
            return "unknown"
        sender = await db.scalar(select(Event.actor_id).where(
            Event.company_id==row.company_id, Event.file_id==row.file_id, Event.channel==row.channel,
            Event.action=="pending").order_by(Event.id.desc()).limit(1))
        ok = False
        file_kind = ""
        try:
            access = await _access(db, row.company_id, sender)
            access.check(ADMIN)
            file = await original(db, access, row.file_id)
            file_kind = file.kind
            ok = True
        except (PermissionError, ManagementError, HTTPException):
            pass
        claim = await _append(db, row, "processing", delay=LEASE)
        event_id = str(uuid5(NAMESPACE_URL,
            f"erp.exchange.v1/{row.company_id}/{row.file_id}/{row.channel}/{row.destination_hash}"))
        msg = OutboxPublishMessage(event_id=event_id, company_id=row.company_id,
            event_type="exchange.file_available", aggregate_type="exchange_file", aggregate_id=str(row.file_id),
            payload=canonical(dict(event_id=event_id, company_id=row.company_id, file_id=row.file_id,
                event="exchange.file_available", kind=file_kind)).decode(), attempt_number=claim.attempts)
        return Job(claim.id, msg, row.channel, ok, row.destination_hash)
    return None


async def run_one(factory, publisher_factory=NotificationPublisher, *, company_id=None):
    """Call from a dedicated process with the configured application role only."""
    if company_id is not None and (type(company_id) is not int or company_id < 1):
        raise ValueError("Invalid company")
    try:
        async with factory.begin() as db:
            job = await _claim(db, company_id)
    except DBAPIError as exc:
        if getattr(exc.orig,"sqlstate",None) in ("23505","40001","40P01"):
            return "contended"
        raise
    if not isinstance(job, Job):
        return job
    status, code, delay = "sent", None, None
    try:
        route = config(job.msg.company_id)[1].get(job.channel)
        if not job.valid or not route or destination(job.channel, route) != job.dest:
            raise DeliveryFailure("changed", permanent=True)
        await publisher_factory(job.channel, route).publish(message=job.msg)
    except DeliveryFailure as failure:
        code = failure.code
        if failure.uncertain:
            status = "unknown"
        elif failure.permanent or job.msg.attempt_number > len(DELAYS):
            status = "exhausted"
        else:
            status = "failed"
            delay = DELAYS[job.msg.attempt_number-1]
    except Exception:
        code, status = "unconfirmed", "unknown"
    async with factory.begin() as db:
        await db.execute(text("SELECT pg_advisory_xact_lock(21261214, :id)"), {"id":job.event})
        previous = await db.scalar(latest(job.msg.company_id).where(Event.id==job.event))
        if not previous:
            return "superseded"
        await _append(db, previous, status, error=code, delay=delay)
    return status

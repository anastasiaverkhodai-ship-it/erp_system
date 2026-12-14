"""Internal decisions over existing ERP payments. No bank transport or signatures."""
from collections import defaultdict
from uuid import uuid4
from datetime import datetime
from decimal import Decimal
from zoneinfo import ZoneInfo

from sqlalchemy import func, select

from app.models.bank_account import BankAccount
from app.models.cash_desk import CashDesk
from app.models.counterparty import Counterparty
from app.models.payment import Payment
from app.models.treasury import TreasuryEvent as Event
from app.schemas.treasury import Decision, Horizon, Match, Request
from app.services.bank_statement_payment_orchestration_service import reconcile_bank_statement_line_to_payment
from app.services.management import fingerprint
from app.services.management_analysis import ManagementError
from app.services.payment_lifecycle_service import (
    cancel_payment, confirm_payment, create_payment_draft, get_locked_payment, revalidate_payment_references,
)
from app.services.payment_types import PaymentDirection
from app.services.treasury_forecast import project, require_funds
from app.services.treasury_sources import read_position


READ = ("counterparties.read", "bank_accounts.read", "cash_desks.read", "payments.read")
MANAGE = "payments.manage"
REVIEW = "journal_entries.approve"


def today():
    return datetime.now(ZoneInfo("Europe/Kyiv")).date()


def source(payment):
    if payment.bank_account_id and not payment.cash_desk_id:
        return "bank", payment.bank_account_id
    if payment.cash_desk_id and not payment.bank_account_id:
        return "cash", payment.cash_desk_id
    raise ManagementError("Для платежу потрібен один гривневий рахунок або каса.")


def state_of(payment, step):
    if payment.status == "confirmed":
        return "confirmed"
    if payment.status == "cancelled":
        return {"reject": "rejected", "withdraw": "withdrawn"}.get(step, "cancelled")
    return {"submit": "pending", "approve": "approved"}.get(step, "draft")


def actions(payment, step, actor, rights, day):
    if MANAGE not in rights or payment.status != "draft":
        return []
    author = actor == payment.created_by
    due = payment.payment_date
    if step is None:
        return ["submit"] if payment.direction == "outgoing" and author and due >= day else []
    if step == "submit" and not author and REVIEW in rights:
        return ["approve", "reject"] if due >= day else ["reject"]
    allowed = ["withdraw"] if author and step in ("expect", "submit", "approve") else []
    if step in ("expect", "approve") and due == day:
        allowed.append("confirm")
    return allowed


def _identity(access, data, payment_id):
    return fingerprint([access.company.id, access.actor_id, type(data).__name__, payment_id,
                        data.model_dump(mode="json")])


def _response(row):
    return dict(id=row.id, action=row.action, payment_id=row.payment_id,
                reconciliation_id=row.reconciliation_id)


async def replay(db, access, data, payment_id=None):
    row = await db.scalar(select(Event).where(
        Event.company_id == access.company.id, Event.request_key == data.request_key))
    if row and row.request_hash != _identity(access, data, payment_id):
        raise ManagementError("Цей номер запиту вже використано з іншими даними.")
    return _response(row) if row else None


async def _entries(db, access, day):
    cid = access.company.id
    history = defaultdict(list)
    for row in await db.scalars(select(Event).where(Event.company_id == cid).order_by(Event.sequence_no)):
        history[row.payment_id].append(dict(action=row.action, at=row.created_at, reason=row.reason,
                                            actor_id=row.actor_id, reconciliation_id=row.reconciliation_id))
    # Legacy confirmed payments remain in the bank control. Only drafts with a
    # specific source, dated future commitments and treasury decisions need cards.
    linked = select(Event.payment_id).where(Event.company_id == cid)
    rows = (await db.execute(select(Payment, Counterparty.name).join(Counterparty,
        (Counterparty.company_id == Payment.company_id) & (Counterparty.id == Payment.counterparty_id)
    ).where(Payment.company_id == cid, Payment.currency_code == "UAH",
            (Payment.bank_account_id.is_not(None) | Payment.cash_desk_id.is_not(None)),
            (Payment.status == "draft") | Payment.id.in_(linked) |
            ((Payment.status == "confirmed") & (Payment.payment_date > day))
    ).order_by(Payment.payment_date, Payment.id))).all()
    result = []
    for p, name in rows:
        kind, rid = source(p)
        items = history[p.id]
        step = items[-1]["action"] if items else None
        state = "scheduled" if p.status == "confirmed" and p.payment_date > day else state_of(p, step)
        result.append(dict(id=p.id, number=p.number, date=p.payment_date.isoformat(), amount=format(p.amount, ".2f"),
                           kind=kind, resource_id=rid, counterparty=name, description=p.description or "",
                           direction=p.direction.value, state=state, history=items,
                           overdue=p.status == "draft" and p.payment_date < day,
                           actions=actions(p, step, access.actor_id, access.rights, day)))
    return result


def _statement_option(position, payments, p):
    # A debit may reach the statement before a reviewed payment is posted.
    # Require an explicit, one-to-one pairing in both directions.
    if p["kind"] != "bank" or p["state"] != "approved" or p["date"] != position["as_of"]:
        return None
    competing = [x for x in payments if x["kind"] == "bank" and x["resource_id"] == p["resource_id"]
                 and x["state"] in ("approved", "pending", "draft") and x["direction"] == "outgoing"
                 and x["date"] == p["date"] and x["amount"] == p["amount"]]
    if len(competing) != 1:
        return None
    lines = [r for r in position["reconciliation"]["lines"]
             if r["bank_account_id"] == p["resource_id"] and r["status"] == "unmatched"
             and not r["candidate_ids"] and r["date"] == p["date"] and r["amount"] == "-" + p["amount"]]
    return lines[0]["id"] if len(lines) == 1 else None


async def overview(db, access, horizon, day, *, settle=None):
    cid = access.company.id
    position = await read_position(db, cid, day)
    payments = await _entries(db, access, day)
    if settle:
        pid, line_id = settle
        item = next((p for p in payments if p["id"] == pid), None)
        if not item or _statement_option(position, payments, item) != line_id:
            raise ManagementError("Немає однозначного збігу заявки зі списанням у виписці.")
        # Exempt only this debit for this posting. A successful match must
        # subsequently be verified by the reconciliation service before commit.
        audit = position["reconciliation"]
        audit["lines"] = [line for line in audit["lines"] if line["id"] != line_id]
    else:
        for p in payments:
            if "confirm" in p["actions"] and (line_id := _statement_option(position, payments, p)):
                p["actions"].remove("confirm")
                p["actions"].append("confirm_match")
                p["statement_line_id"] = line_id
    return project(position, payments, horizon)


async def dashboard(db, access, horizon):
    access.check(*READ)
    manage = MANAGE in access.rights
    partners = []
    if manage:
        partners = [dict(id=i, name=n) for i, n in await db.execute(select(Counterparty.id, Counterparty.name)
                    .where(Counterparty.company_id == access.company.id, Counterparty.is_active.is_(True))
                    .order_by(Counterparty.name, Counterparty.id))]
    return dict(company_id=access.company.id, company_name=access.company.name, can_manage=manage,
                can_approve=manage and REVIEW in access.rights, counterparties=partners,
                **await overview(db, access, horizon, today()))


async def _match(db, cid, actor, data, day):
    position = await read_position(db, cid, day)
    audit = position["reconciliation"]
    line = next((r for r in audit["lines"] if r["id"] == data.line_id), None)
    if not line or line["status"] != "candidate" or line["candidate_ids"] != [data.payment_id]:
        raise ManagementError("Немає однозначного збігу. Повторіть звірку виписки та платежу.")
    hit = next((r for r in audit["unmatched_payments"] if r["id"] == data.payment_id), None)
    if not hit or not hit["posted"] or hit["unmatched_amount"] != line["amount"]:
        raise ManagementError("Перевірте суму, проведення та відкритий залишок платежу.")
    result = await reconcile_bank_statement_line_to_payment(db, company_id=cid,
        bank_statement_line_id=line["id"], payment_id=data.payment_id,
        matched_amount=abs(Decimal(line["amount"])), created_by=actor)
    return result.payment, result.reconciliation.id


async def _account(db, cid, kind, rid):
    model = BankAccount if kind == "bank" else CashDesk
    account_id = await db.scalar(select(model.accounting_account_id).where(
        model.id == rid, model.company_id == cid, model.currency_code == "UAH", model.is_active.is_(True)
    ).with_for_update(read=True))
    if not account_id:
        raise ManagementError("Каса або рахунок недоступні для цього підприємства.")
    return account_id


def authorize(access, data):
    access.check(*READ, MANAGE)
    if isinstance(data, Decision) and data.action in ("approve", "reject"):
        access.check(REVIEW)


async def transition(db, access, data, payment_id=None):
    authorize(access, data)
    existing = await replay(db, access, data, payment_id)
    if existing:
        return existing
    cid, actor, day = access.company.id, access.actor_id, today()
    link_id = None
    if isinstance(data, Request):
        if data.payment_date < day:
            raise ManagementError("Для нової заявки виберіть сьогоднішню або майбутню дату.")
        payment = await create_payment_draft(db, company_id=cid, counterparty_id=data.counterparty_id,
            contract_id=None, number=data.number, direction=PaymentDirection(data.direction),
            payment_date=data.payment_date, currency_code="UAH", amount=Decimal(data.amount),
            created_by=actor, description=data.description,
            bank_account_id=data.resource_id if data.kind == "bank" else None,
            cash_desk_id=data.resource_id if data.kind == "cash" else None)
        step = "submit" if data.direction == "outgoing" else "expect"
    elif isinstance(data, Match):
        payment, link_id = await _match(db, cid, actor, data, day)
        step = "reconcile"
    else:
        payment = await get_locked_payment(db, company_id=cid, payment_id=payment_id)
        step = "confirm" if data.action == "confirm_match" else data.action
    if payment.currency_code != "UAH":
        raise ManagementError("Для цього календаря потрібен платіж у гривнях.")
    kind, rid = source(payment)
    last = await db.scalar(select(Event).where(
        Event.company_id == cid, Event.payment_id == payment.id).order_by(Event.sequence_no.desc()).limit(1))
    if isinstance(data, Decision):
        if step in ("approve", "reject") and payment.created_by == actor:
            raise PermissionError
        if step not in actions(payment, last.action if last else None, actor, access.rights, day):
            raise ManagementError("Статус, дата або автор заявки не дозволяють цю дію.")
    if step in ("reject", "withdraw", "reconcile"):
        account_id = last.source_account_id if last else None
    else:
        await revalidate_payment_references(db, payment=payment)
        account_id = await _account(db, cid, kind, rid)
        if last and last.source_account_id != account_id:
            raise ManagementError("Змінився обліковий рахунок. Відкличте заявку й перевірте її реквізити.")
    paired = isinstance(data, Decision) and data.action == "confirm_match"
    if paired and (payment.direction != "outgoing" or kind != "bank"):
        raise ManagementError("Для звірки виберіть банківське списання.")
    if step in ("approve", "confirm") and payment.direction == "outgoing":
        view = await overview(db, access, Horizon(days=1), day,
                              settle=(payment.id, data.statement_line_id) if paired else None)
        require_funds(view, kind, rid, format(payment.amount, ".2f"), already_reserved=step == "confirm")
    latest = await db.scalar(select(func.max(Event.sequence_no)).where(Event.company_id == cid))
    row = Event(company_id=cid, actor_id=actor, payment_id=payment.id, source_account_id=account_id,
                sequence_no=(latest or 0) + 1, action=step, reason=getattr(data, "reason", None),
                reconciliation_id=link_id, request_key=data.request_key, request_hash=_identity(access, data, payment_id))
    db.add(row)
    await db.flush()
    if step == "confirm":
        await confirm_payment(db, company_id=cid, payment_id=payment.id, confirmed_by=actor)
        if paired:
            # One transaction, or neither a payment nor a reconciliation.
            match = Match(request_key=uuid4().hex, line_id=data.statement_line_id, payment_id=payment.id)
            await transition(db, access, match)
    elif step in ("reject", "withdraw"):
        await cancel_payment(db, company_id=cid, payment_id=payment.id, cancelled_by=actor)
    return _response(row)

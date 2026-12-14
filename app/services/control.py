"""Evaluate the same document snapshot as the PostgreSQL posting triggers."""
from decimal import Decimal

from sqlalchemy import select, text

from app.models.control import ControlEvent as Event
from app.services.management import fingerprint
from app.services.management_analysis import ManagementError


READ = {
    "policy": (),
    "warehouse": ("documents.read", "accounting_rules.read"),
    "trade": ("trade_documents.read", "counterparties.read"),
    "payment": ("payments.read", "counterparties.read", "bank_accounts.read", "cash_desks.read"),
    "period": ("accounting.periods.read",),
}
SUBMIT = {"policy": "companies.update", "period": "accounting.periods.manage",
          "payment": "payments.manage", "trade": "trade_documents.create", "warehouse": "documents.create"}
REVIEW = {"policy": "journal_entries.approve", "period": "journal_entries.approve",
          "payment": "journal_entries.approve", "trade": "trade_documents.confirm", "warehouse": "documents.approve"}
AUDIT = ("users.read", "companies.update")
_TABLES = {
    "warehouse": ("documents", "status='draft'"),
    "trade": ("trade_documents", "status='draft'"),
    "payment": ("payments", "status='draft' AND direction='outgoing'"),
    "period": ("accounting_periods", "status='closed' AND is_locked"),
}
_NAMES = {"policy": "Ліміт витрат", "period": "Відкриття періоду", "payment": "Платіж",
          "trade": "Торговий документ", "warehouse": "Складський документ"}
_TYPES = {"receipt": "Надходження", "issue": "Вибуття", "adjustment": "Коригування"}


def permitted(access, kind):
    if kind == "policy":
        return bool({"companies.update", "journal_entries.approve"} & access.rights)
    return access.rights.issuperset(READ[kind])


def _decision(e):
    return dict(id=e.id, kind=e.kind, target_id=e.target_id, action=e.action,
                actor_id=e.actor_id, created_at=e.created_at.isoformat(), reason=e.reason,
                amount=format(e.amount, ".2f") if e.amount is not None else None, currency=e.currency,
                source_hash=e.source_hash, policy_id=e.policy_id, previous=e.prev_id)


def _state(kind, card, previous, policy):
    if not card["ready"]:
        return "blocked"
    if not previous:
        return "draft"
    if kind == "policy" and previous.action == "approve":
        return "approved"
    if previous.source_hash != card["source_hash"] or previous.policy_id != (policy.id if policy else None):
        return "stale"
    if previous.action == "approve" and previous.needs_exception:
        return "exception"
    return {"propose": "pending", "submit": "pending", "withdraw": "withdrawn", "approve": "approved",
            "reject": "rejected", "allow": "approved"}[previous.action]


def actions(access, kind, card, state, previous):
    if state == "blocked":
        return []
    actor, rights = access.actor_id, access.rights
    if state in ("draft", "withdrawn", "rejected", "stale") or kind == "policy" and state == "approved":
        if SUBMIT[kind] in rights and card["author"] in (None, actor):
            return ["propose" if kind == "policy" else "submit"]
        return []
    if actor == previous.submitter_id:
        return ["withdraw"]
    if state == "pending" and REVIEW[kind] in rights:
        return ["approve", "reject"]
    if state == "exception" and actor != previous.reviewer_id and "companies.update" in rights:
        return ["allow", "reject"]
    return []


def item(access, kind, key, card, previous, policy):
    state = _state(kind, card, previous, policy)
    amount = card["amount"]
    if kind == "policy":
        amount = format(previous.limit_amount, ".2f") if previous else None
    over = bool(card["spend"] and amount is not None and
                (card["currency"] != "UAH" or Decimal(amount) > policy.limit_amount or Decimal(amount) <= 0))
    title = _NAMES[kind] + (" · " + card["number"] if kind != "policy" else "")
    if kind == "policy":
        subtitle = "За одну операцію · зміна після незалежного погодження"
    elif kind == "period":
        subtitle = "Потрібне окреме рішення перед повторним відкриттям"
    elif kind == "warehouse":
        subtitle = _TYPES[card["type"]]
    else:
        subtitle = card["type"]
    details = {}
    if card["author"]:
        details["Автор №"] = str(card["author"])
    if kind == "trade":
        details["Операція"] = ("Закупівля" if card["spend"] else "Продаж") + (
            " · рахунок" if card["subtype"] == "invoice" else " · замовлення")
    for field, name in (("rows", "Рядків"), ("rule", "Правило №"), ("bank", "Банківський рахунок №"),
                        ("cash", "Каса №")):
        if card[field] is not None:
            details[name] = str(card[field])
    if previous and previous.rule_id:
        details["Погоджуване правило №"] = str(previous.rule_id)
    if previous:
        details["Останнє рішення №"] = str(previous.id)
        details["Подав користувач №"] = str(previous.submitter_id)
        details["Підстава"] = previous.reason
    if over:
        details["Контроль витрати"] = ("Сума перевищує ліміт" if card["currency"] == "UAH" and Decimal(amount) > 0
                                      else "Потрібна ручна перевірка оцінки в гривнях")
    if state in ("stale", "blocked"):
        details["Перевірте"] = ("Змінилась підстава або ліміт. Подайте заново." if state == "stale"
                             else "Перевірте період, рядки, ПДВ і правила проведення.")
    digest = fingerprint([access.company.id, kind, key, card["source_hash"],
                          previous.id if previous else None, policy.id if policy else None])
    return dict(kind=kind, target_id=key, rules=card.get("rules") or [], title=title, subtitle=subtitle, day=card["day"], amount=amount,
                currency=card["currency"], state=state, exception=over, details=details,
                actions=actions(access, kind, card, state, previous), hash=digest)


async def active(db, cid):
    return await db.scalar(select(Event).where(Event.company_id == cid, Event.kind == "policy",
                           Event.action == "approve").order_by(Event.id.desc()).limit(1))


async def _previous(db, cid, kind, target):
    return await db.scalar(select(Event).where(Event.company_id == cid, Event.kind == kind,
                           Event.target_id == target).order_by(Event.id.desc()).limit(1))


async def _card(db, cid, kind, key):
    return await db.scalar(text("SELECT erp_control_card(:cid,:kind,:key)"), dict(cid=cid, kind=kind, key=key))


async def overview(db, access):
    cid = access.company.id
    policy = await active(db, cid)
    kinds = [k for k in READ if permitted(access, k) and (policy or k == "policy")]
    events = (await db.scalars(select(Event).where(Event.company_id == cid, Event.kind.in_(kinds))
              .order_by(Event.id.desc()).limit(100))).all()
    items = []
    for kind in kinds:
        if kind == "policy":
            cards = [(cid, await _card(db, cid, kind, cid))]
        else:
            table, condition = _TABLES[kind]
            # Table and predicate come exclusively from the constants above.
            cards = (await db.execute(text(f"SELECT id,erp_control_card(:cid,:kind,id) FROM {table} "
                f"WHERE company_id=:cid AND {condition} ORDER BY id DESC"), dict(cid=cid, kind=kind))).all()
        if not cards:
            continue
        latest = {e.target_id: e for e in await db.scalars(select(Event).where(
            Event.company_id == cid, Event.kind == kind).distinct(Event.target_id).order_by(
            Event.target_id, Event.id.desc()))}
        for key, card in cards:
            if card is not None:
                items.append(item(access, kind, key, card, latest.get(key), policy))
    return dict(company_id=cid, company_name=access.company.name, can_audit=access.rights.issuperset(AUDIT),
                limit=format(policy.limit_amount, ".2f") if policy else None,
                items=items, decisions=[_decision(e) for e in events])


async def replay(db, access, data):
    if not permitted(access, data.kind):
        raise PermissionError
    existing = await db.scalar(select(Event).where(Event.company_id == access.company.id,
                                                   Event.request_key == data.request_key))
    if existing is None:
        return None
    if existing.actor_id != access.actor_id or existing.request_hash != fingerprint(data.model_dump(mode="json")):
        raise ManagementError("Номер запиту вже використаний для іншого рішення.")
    return _decision(existing)


async def decide(db, access, data):
    result = await replay(db, access, data)
    if result:
        return result
    cid = access.company.id
    policy = await active(db, cid)
    if not policy and data.kind != "policy":
        raise ManagementError("Спочатку погодьте ліміт підприємства.")
    card = await _card(db, cid, data.kind, data.target_id)
    if not card:
        raise ManagementError("Запис недоступний для погодження.")
    previous = await _previous(db, cid, data.kind, data.target_id)
    view = item(access, data.kind, data.target_id, card, previous, policy)
    if data.hash != view["hash"]:
        raise ManagementError("Документ або рішення змінилися. Оновіть перелік.")
    if data.action not in view["actions"]:
        raise PermissionError
    record = Event(company_id=cid, kind=data.kind, target_id=data.target_id, actor_id=access.actor_id,
                   action=data.action, rule_id=data.rule_id, prev_id=previous.id if previous else None,
                   policy_id=policy.id if policy else None, source_hash=card["source_hash"],
                   limit_amount=Decimal(data.limit) if data.limit else None, reason=data.reason,
                   request_key=data.request_key, request_hash=fingerprint(data.model_dump(mode="json")))
    db.add(record)
    await db.flush()
    await db.refresh(record)
    return _decision(record)

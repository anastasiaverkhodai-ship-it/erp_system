"""Company review journal. Recording a conclusion never activates a mapping."""

import asyncio
import csv
from datetime import date
from hashlib import sha256
from io import StringIO
import json
from pathlib import Path

from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.company import Company
from app.models.payroll_mapping_review import PayrollMappingReviewEvent as Event
from app.models.permission import Permission
from app.models.rbac import role_permissions
from app.models.user import User
from app.models.user_company_role import UserCompanyRole
from app.schemas.payroll_mapping_review import (
    MappingDecision, ReviewEventRead, ReviewPolicyChange,
)
from scripts.verify_phase13_review_bundle import TARGET, verify


# The review is of this candidate, not whatever branch happens to be deployed.
ROOT = Path(__file__).resolve().parents[2]
MANIFEST = "40afac02111c01a65b76089f5aefd3e0cfb4ab097e2225b789e76d278e9ea902"
REVIEWED_COMMIT = "6fb897656e99b68144a918034be93978fca6f32c"
SET_POLICY = "companies.update"
RECORD_DECISION = "employees.manage"


class ReviewConflict(ValueError):
    pass


class CandidateUnavailable(Exception):
    pass


def catalog(root: Path = ROOT, *, verify_sources=False):
    """Pin the IDs to the independently reproducible, unsigned review package."""
    folder = root / TARGET
    try:
        manifest = (folder / "review_manifest.json").read_bytes()
        if sha256(manifest).hexdigest() != MANIFEST:
            raise CandidateUnavailable()
        expected = json.loads(manifest)["unsigned_templates_sha256"]["field_review.csv"]
        data = (folder / "field_review.csv").read_bytes()
        if sha256(data).hexdigest() != expected:
            raise CandidateUnavailable()
        if verify_sources and verify(root) != MANIFEST:
            raise CandidateUnavailable()
        return {r["review_id"]: r["label"] for r in
                csv.DictReader(StringIO(data.decode("utf-8-sig"), newline=""))}
    except (OSError, KeyError, ValueError, SyntaxError, csv.Error) as exc:
        raise CandidateUnavailable() from exc


async def access(db: AsyncSession, company_id: int, actor_id: int):
    roles = select(Permission.name).join(
        role_permissions, role_permissions.c.permission_id == Permission.id,
    ).join(
        UserCompanyRole, UserCompanyRole.role_id == role_permissions.c.role_id,
    ).join(Company, Company.id == UserCompanyRole.company_id).where(
        Company.id == company_id, Company.is_active.is_(True),
        UserCompanyRole.user_id == actor_id, UserCompanyRole.is_active.is_(True),
        Permission.name.in_((SET_POLICY, RECORD_DECISION)),
    )
    return set((await db.scalars(roles)).all())


async def current_policy(db, company_id):
    policy = (await db.execute(
        select(Event.id, Event.mode).where(
            Event.company_id == company_id, Event.kind == "policy"
        ).order_by(Event.id.desc()).limit(1)
    )).first()
    return (policy.id, policy.mode) if policy else (None, "written_only")


async def history(db, company_id, permissions, before_id=None):
    query = select(Event).where(Event.company_id == company_id)
    if RECORD_DECISION not in permissions:
        # Changing a company setting does not grant access to personal details.
        query = query.where(Event.kind == "policy")
    if before_id is not None:
        query = query.where(Event.id < before_id)
    rows = (await db.scalars(query.order_by(Event.id.desc()).limit(50))).all()
    policy_id, mode = await current_policy(db, company_id)
    fields = catalog()
    return dict(
        company_id=company_id, policy_id=policy_id, mode=mode,
        can_set_policy=SET_POLICY in permissions,
        can_record=RECORD_DECISION in permissions,
        manifest_sha256=MANIFEST, reviewed_commit=REVIEWED_COMMIT,
        fields=[dict(review_id=k, label=v) for k, v in fields.items()],
        events=[ReviewEventRead.model_validate(e) for e in rows],
        official_generation="BLOCKED",
    )


def decision_payload(command: MappingDecision, actor: User, fields):
    if (command.manifest_sha256 != MANIFEST or command.reviewed_commit != REVIEWED_COMMIT
            or not set(command.field_ids).issubset(fields)):
        raise ReviewConflict("Змініть обсяг або оновіть версію матеріалів.")
    if command.method == "oral":
        # The recorder attests to hearing a different person. Independence
        # from authors and authority still require an actual human check.
        reviewer = " ".join(command.reviewer_name.casefold().split())
        first, last = actor.first_name.casefold().strip(), actor.last_name.casefold().strip()
        if (reviewer in {f"{first} {last}", f"{last} {first}"}
                or command.reviewer_ref.casefold() in {actor.email.casefold(), f"user:{actor.id}"}):
            raise ReviewConflict("Усне рішення має надати інший незалежний фахівець.")
    return command.model_dump(
        mode="json", exclude={"request_key", "expected_policy_id", "method"}
    )


async def record(db: AsyncSession, company_id: int, actor: User,
                 command: ReviewPolicyChange | MappingDecision):
    if isinstance(command, MappingDecision):
        fields = await asyncio.to_thread(catalog, verify_sources=True)
        payload = decision_payload(command, actor, fields)
        kind = command.method
    else:
        payload = {"reason": command.reason}
        kind = "policy"
    request_data = [company_id, actor.id, kind, command.model_dump(mode="json")]
    fingerprint = sha256(json.dumps(
        request_data, sort_keys=True, ensure_ascii=False, separators=(",", ":")
    ).encode()).hexdigest()

    # Lock before reading, so two requests based on the same setting cannot
    # both replace it. The insert guard uses this same transaction lock.
    await db.execute(text("SELECT pg_advisory_xact_lock(132613, :company_id)"),
                     {"company_id": company_id})
    existing = await db.scalar(select(Event).where(
        Event.company_id == company_id, Event.request_key == command.request_key
    ))
    if existing is not None:
        if existing.request_fingerprint != fingerprint or existing.actor_id != actor.id:
            raise ReviewConflict("Цей ключ запиту вже використано.")
        return existing

    policy_id, mode = await current_policy(db, company_id)
    if policy_id != command.expected_policy_id:
        raise ReviewConflict("Режим змінився. Оновіть сторінку та перевірте дані.")
    if kind == "oral" and mode != "oral_or_written":
        raise ReviewConflict("Дозволено лише письмові рішення.")
    if kind == "policy":
        policy_id, mode = None, command.mode
    event = Event(company_id=company_id, actor_id=actor.id, mode=mode, kind=kind,
                  request_key=command.request_key, request_fingerprint=fingerprint,
                  policy_id=policy_id, payload=payload)
    db.add(event)
    await db.flush()
    return event


async def coverage(db, company_id: int, income_month: str, effective_on: date):
    """Latest recorded conclusion per ID for one income month and form date.

    Changing the recording mode is prospective. The original reviewer, scope,
    date and method are preserved. The result is not used as release authority.
    """
    fields = await asyncio.to_thread(catalog, verify_sources=True)
    records = await db.execute(text("""
        SELECT DISTINCT ON (f.field_id) f.field_id, e.id, e.kind, e.payload->>'decision'
        FROM public.payroll_mapping_review_events e
        CROSS JOIN LATERAL jsonb_array_elements_text(e.payload->'field_ids') f(field_id)
        WHERE e.company_id = :company_id AND e.kind IN ('written','oral')
          AND e.payload->>'manifest_sha256' = :manifest
          AND e.payload->>'reviewed_commit' = :reviewed_commit
          AND jsonb_exists(e.payload->'income_months', :month)
          AND (e.payload->>'applicable_from')::date <= :day
          AND ((e.payload->>'applicable_through') IS NULL OR
               (e.payload->>'applicable_through')::date >= :day)
        ORDER BY f.field_id, e.id DESC
    """), dict(company_id=company_id, manifest=MANIFEST, reviewed_commit=REVIEWED_COMMIT,
               month=income_month, day=effective_on))
    by_field = {key: (event, method, result) for key, event, method, result in records}
    counts = dict(approve=0, reject=0, pending=0)
    rows = []
    for key, label in fields.items():
        event, method, result = by_field.get(key, (None, None, "pending"))
        counts[result] += 1
        rows.append(dict(review_id=key, label=label, decision=result, event_id=event, method=method))
    return dict(company_id=company_id, income_month=income_month, effective_on=effective_on,
                manifest_sha256=MANIFEST, reviewed_commit=REVIEWED_COMMIT,
                fields=rows, counts=counts, official_generation="BLOCKED",
                registry_updated=False, r12h="OPEN")

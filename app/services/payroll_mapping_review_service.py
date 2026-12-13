"""Separate product and company review journals. Recording a conclusion never activates a mapping."""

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
from app.models.payroll_mapping_review import PayrollMappingReviewEvent
from app.models.payroll_product_review import PayrollProductReviewEvent
from app.models.permission import Permission
from app.models.rbac import role_permissions, user_roles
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
SET_POLICY = "mapping_review.policy"
# Computed only when the actor holds all required rights in the same scope.
MANAGE_PROFILES = "can_manage_review_profiles"
READ_DECISION = "mapping_review.read"
METHODS = {"oral": "mapping_review.oral", "written": "mapping_review.written"}
PRODUCT_DEFAULT = "oral_or_written"
COMPANY_DEFAULT = "written_only"


def scope_name(company_id):
    return "phase13_product" if company_id is None else "company"


def _journal(company_id):
    if company_id is None:
        return PayrollProductReviewEvent, {}
    return PayrollMappingReviewEvent, {"company_id": company_id}


class ReviewConflict(ValueError):
    pass


class CandidateUnavailable(Exception):
    pass


def _form_catalog(root: Path = ROOT, *, verify_sources=False) -> tuple[dict[str, str], date]:
    """Read the field labels and the common form date from the same pinned bytes."""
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
        rows = list(csv.DictReader(StringIO(data.decode("utf-8-sig"), newline="")))
        # The v11 packet has a single effective date across all four annexes.
        # A future mixed-version packet needs per-form handling, not min/max.
        raw_date, = {r["form_effective_from"] for r in rows}
        form_date = date.fromisoformat(raw_date or "")
        if form_date.isoformat() != raw_date:
            raise CandidateUnavailable()
        return {r["review_id"]: r["label"] for r in rows}, form_date
    except (OSError, KeyError, ValueError, SyntaxError, csv.Error) as exc:
        raise CandidateUnavailable() from exc


def catalog(root: Path = ROOT, *, verify_sources=False):
    fields, _ = _form_catalog(root, verify_sources=verify_sources)
    return fields


def profile_rights(granted: set[str], *, product: bool) -> set[str]:
    """Profiles combine within one scope only. Company protections still apply."""
    rights = set()
    if SET_POLICY in granted and (product or "companies.update" in granted):
        rights.add(SET_POLICY)
        if {"users.read", "users.update"} <= granted:
            rights.add(MANAGE_PROFILES)
    if READ_DECISION in granted and (product or "employees.manage" in granted):
        rights.add(READ_DECISION)
        rights.update(granted.intersection(METHODS.values()))
    return rights


async def access(db: AsyncSession, company_id: int | None, actor_id: int):
    roles = select(Permission.name).join(
        role_permissions, role_permissions.c.permission_id == Permission.id,
    )
    if company_id is None:
        roles = roles.join(user_roles, user_roles.c.role_id == role_permissions.c.role_id).where(
            user_roles.c.user_id == actor_id
        )
    else:
        roles = roles.join(
            UserCompanyRole, UserCompanyRole.role_id == role_permissions.c.role_id,
        ).join(Company, Company.id == UserCompanyRole.company_id).where(
            Company.id == company_id, Company.is_active.is_(True),
            UserCompanyRole.user_id == actor_id, UserCompanyRole.is_active.is_(True),
        )
    return profile_rights(set((await db.scalars(roles)).all()), product=company_id is None)


async def current_policy(db, company_id):
    model, filters = _journal(company_id)
    policy = (await db.execute(
        select(model.id, model.mode).filter_by(kind="policy", **filters)
        .order_by(model.id.desc()).limit(1)
    )).first()
    default = PRODUCT_DEFAULT if company_id is None else COMPANY_DEFAULT
    return (policy.id, policy.mode) if policy else (None, default)


async def history(db, company_id, permissions, before_id=None):
    model, filters = _journal(company_id)
    query = select(model).filter_by(**filters)
    if READ_DECISION not in permissions:
        query = query.where(model.kind == "policy")
    if before_id is not None:
        query = query.where(model.id < before_id)
    rows = (await db.scalars(query.order_by(model.id.desc()).limit(50))).all()
    policy_id, mode = await current_policy(db, company_id)
    fields, form_date = _form_catalog()
    return dict(
        scope=scope_name(company_id), form_effective_from=form_date,
        company_id=company_id, policy_id=policy_id, mode=mode,
        can_manage_profiles=MANAGE_PROFILES in permissions,
        can_set_policy=SET_POLICY in permissions,
        can_read=READ_DECISION in permissions,
        can_record=not permissions.isdisjoint(METHODS.values()),
        can_oral=METHODS["oral"] in permissions,
        can_written=METHODS["written"] in permissions,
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


async def record(db: AsyncSession, company_id: int | None, actor: User,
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
    model, filters = _journal(company_id)
    if company_id is None:
        await db.execute(text("SELECT pg_advisory_xact_lock(132614, 0)"))
    else:
        await db.execute(text("SELECT pg_advisory_xact_lock(132613, :company_id)"),
                         {"company_id": company_id})
    existing = await db.scalar(select(model).filter_by(request_key=command.request_key, **filters))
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
    event = model(actor_id=actor.id, mode=mode, kind=kind, request_key=command.request_key,
                  request_fingerprint=fingerprint, policy_id=policy_id, payload=payload, **filters)
    db.add(event)
    await db.flush()
    return event


async def _latest_decisions(db, company_id, income_month, effective_on):
    # Both SQL fragments are fixed here. A missing company never means all companies.
    table, condition = (
        ("payroll_product_review_events", "TRUE") if company_id is None else
        ("payroll_mapping_review_events", "e.company_id = :company_id")
    )
    records = await db.execute(text(f"""
        SELECT DISTINCT ON (f.field_id) f.field_id, e.id, e.kind, e.payload->>'decision'
        FROM public.{table} e
        CROSS JOIN LATERAL jsonb_array_elements_text(e.payload->'field_ids') f(field_id)
        WHERE {condition} AND e.kind IN ('written','oral')
          AND e.payload->>'manifest_sha256' = :manifest
          AND e.payload->>'reviewed_commit' = :reviewed_commit
          AND jsonb_exists(e.payload->'income_months', :month)
          AND (e.payload->>'applicable_from')::date <= :day
          AND ((e.payload->>'applicable_through') IS NULL OR
               (e.payload->>'applicable_through')::date >= :day)
        ORDER BY f.field_id, e.id DESC
    """), dict(company_id=company_id, manifest=MANIFEST, reviewed_commit=REVIEWED_COMMIT,
               month=income_month, day=effective_on))
    return {key: (event, method, result) for key, event, method, result in records}


async def coverage(db, company_id: int | None, income_month: str, effective_on: date):
    """Report decisions for an income month on the date the form applies.

    A historical income month can be reviewed using a later form. An earlier
    statutory rule must never backdate the form itself. This is coverage of
    recorded decisions only, not a decision on filing eligibility.
    """
    fields, form_date = await asyncio.to_thread(_form_catalog, verify_sources=True)
    applicable = effective_on >= form_date
    by_field = await _latest_decisions(db, company_id, income_month, effective_on) if applicable else {}
    counts = dict(approve=0, reject=0, pending=0)
    rows = []
    for key, label in fields.items():
        event, method, result = by_field.get(key, (None, None, "pending"))
        counts[result] += 1
        rows.append(dict(review_id=key, label=label, decision=result, event_id=event, method=method))
    return dict(company_id=company_id, scope=scope_name(company_id),
                income_month=income_month, effective_on=effective_on,
                manifest_sha256=MANIFEST, reviewed_commit=REVIEWED_COMMIT,
                form_effective_from=form_date, form_applicable=applicable,
                fields=rows, counts=counts, official_generation="BLOCKED",
                registry_updated=False, r12h="OPEN")

"""Assign just the predefined review profiles through existing scoped memberships."""

from hashlib import sha256
import json

from sqlalchemy import delete, func, select, text

from app.models.payroll_product_review import PayrollReviewProfileChange as Change
from app.models.permission import Permission
from app.models.rbac import role_permissions, user_roles
from app.models.role import Role
from app.models.user import User
from app.models.user_company_role import UserCompanyRole
from app.services import payroll_mapping_review_service as reviews


TEMPLATES = {
    "manager": {reviews.SET_POLICY},
    "observer": {reviews.READ_DECISION},
    "oral": {reviews.READ_DECISION, reviews.METHODS["oral"]},
    "written": {reviews.READ_DECISION, reviews.METHODS["written"]},
}
NAMES = {"p13_review_" + code: code for code in TEMPLATES}


class ProfileUnavailable(ValueError):
    pass


class ProfileDenied(ValueError):
    pass


async def reserved_role(db, role):
    """Generic company user administration cannot mint review access."""
    return role.name in NAMES or bool(await db.scalar(
        select(Permission.id).join(role_permissions).where(
            role_permissions.c.role_id == role.id,
            Permission.name.startswith("mapping_review.", autoescape=True),
        ).limit(1)
    ))


async def _templates(db):
    roles = await db.execute(
        select(Role.id, Role.name, Permission.name)
        .join(role_permissions, role_permissions.c.role_id == Role.id)
        .join(Permission, Permission.id == role_permissions.c.permission_id)
        .where(Role.name.in_(NAMES))
    )
    ids, actual = {}, {}
    for role_id, name, right in roles:
        code = NAMES[name]
        ids[code] = role_id
        actual.setdefault(code, set()).add(right)
    # Never attach a role with additional, unrelated privileges.
    if actual != TEMPLATES:
        raise reviews.ReviewConflict("Склад профілів змінився. Перевірте налаштування доступу.")
    return ids


def _membership(company_id, user_id):
    if company_id is None:
        return select(user_roles.c.role_id).where(user_roles.c.user_id == user_id)
    return select(UserCompanyRole.role_id).filter_by(
        user_id=user_id, company_id=company_id, is_active=True,
    )


async def profile_state(db, company_id, target_id):
    target = await db.scalar(select(User).where(User.id == target_id, User.is_active.is_(True)))
    memberships = set(await db.scalars(_membership(company_id, target_id)))
    if not target or (company_id is not None and not memberships):
        raise ProfileUnavailable()
    ids = await _templates(db)
    selected = sorted(key for key, role_id in ids.items() if role_id in memberships)
    eligible = set(TEMPLATES)
    if company_id is not None:
        granted = await db.scalars(select(Permission.name).join(role_permissions).where(
            role_permissions.c.role_id.in_(memberships)))
        base = set(granted)
        if "companies.update" not in base:
            eligible.discard("manager")
        if "employees.manage" not in base:
            eligible.difference_update({"observer", "oral", "written"})
    last = await db.scalar(select(func.max(Change.id)).where(
        Change.company_id == company_id, Change.target_id == target_id,
    ))
    snapshot = dict(scope=reviews.scope_name(company_id), company_id=company_id,
                    user_id=target_id, display_name=f"{target.last_name} {target.first_name}",
                    profiles=selected, eligible=sorted(eligible))
    version = json.dumps([snapshot, last, ids], sort_keys=True, separators=(",", ":"))
    return dict(snapshot, revision=sha256(version.encode()).hexdigest())


async def assign(db, company_id, actor_id, target_id, command):
    # Serialize edits for this target, including concurrent or repeated requests.
    await db.execute(text("SELECT pg_advisory_xact_lock(132615, :target)"), {"target": target_id})
    if actor_id == target_id or reviews.MANAGE_PROFILES not in await reviews.access(
            db, company_id, actor_id):
        raise ProfileDenied()
    previous = await profile_state(db, company_id, target_id)
    if command.expected_revision != previous["revision"]:
        raise reviews.ReviewConflict("Профілі змінилися. Перезавантажте дані користувача.")
    before, after = set(previous["profiles"]), set(command.profiles)
    if (after - before).difference(previous["eligible"]):
        raise ProfileDenied()
    if before == after:
        return previous
    ids = await _templates(db)
    for code in sorted(before ^ after):
        member = dict(user_id=target_id, role_id=ids[code])
        if company_id is None:
            if code in after:
                await db.execute(user_roles.insert().values(**member))
            else:
                await db.execute(delete(user_roles).filter_by(**member))
        else:
            binding = dict(member, company_id=company_id)
            grant = await db.get(UserCompanyRole, binding)
            if grant is None:
                db.add(UserCompanyRole(**binding, is_active=True))
            else:
                grant.is_active = code in after
    db.add(Change(company_id=company_id, actor_id=actor_id, target_id=target_id,
                  before_profiles=sorted(before), after_profiles=sorted(after), reason=command.reason))
    await db.flush()
    current = await profile_state(db, company_id, target_id)
    if current["profiles"] != sorted(after):
        raise reviews.ReviewConflict("Конфлікт прав. Оновіть профілі.")
    return current

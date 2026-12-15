"""Local team enrollment. All writes go through the private Office functions."""
import asyncio
from hashlib import sha256
import re
import secrets

from fastapi import HTTPException
from sqlalchemy import text

from app.core.security import hash_password


async def team_session(db, user_id, password_hash=None):
    """Version 0 is the first admin. Verify the login hash again after password checking."""
    return await db.scalar(text("SELECT erp_team.session_version(:uid,:checked)"),
                           {"uid": user_id, "checked": password_hash})


async def check_admin(db, cid, actor):
    if not await db.scalar(text("SELECT erp_team.admin_access(:cid,:actor)"), {"cid": cid, "actor": actor}):
        raise HTTPException(403)


async def overview(db, cid):
    roles = await db.execute(text("SELECT name,permissions FROM erp_team.profiles ORDER BY name"))
    members = await db.execute(text("""
        SELECT m.user_id AS id,u.email,u.first_name,u.last_name,p.name AS role,m.expires_at,
            CASE WHEN m.status='pending' AND m.expires_at<=clock_timestamp()
                 THEN 'expired' ELSE m.status END AS status
        FROM erp_team.members m
        JOIN public.users u ON u.id=m.user_id
        JOIN erp_team.profiles p ON p.role_id=m.role_id
        WHERE m.company_id=:cid ORDER BY u.last_name,u.first_name,u.id
    """), {"cid": cid})
    events = await db.execute(text("""
        SELECT u.email,e.action,e.created_at,p.name AS role,a.email AS actor
        FROM erp_team.events e
        JOIN public.users u ON u.id=e.user_id
        JOIN public.users a ON a.id=e.actor_id
        JOIN erp_team.profiles p ON p.role_id=e.role_id
        WHERE e.company_id=:cid ORDER BY e.id DESC LIMIT 100
    """), {"cid": cid})
    return {"roles": roles.mappings().all(), "members": members.mappings().all(),
            "events": events.mappings().all()}


def _digest(code):
    return sha256(code.encode("ascii")).hexdigest()


async def change(db, cid, actor, action, *, member_id=None, role=None, email=None,
                 first_name=None, last_name=None):
    code = secrets.token_urlsafe(32) if action in ("invite", "reissue") else None
    target = await db.scalar(text("""
        SELECT erp_team.change(:cid,:actor,:action,:uid,:profile,:mail,:first,:last,:digest)
    """), {"cid": cid, "actor": actor, "action": action, "uid": member_id, "profile": role,
           "mail": email, "first": first_name, "last": last_name, "digest": _digest(code) if code else None})
    if target is None:
        raise HTTPException(409)
    response = {"ok": True}
    if code:
        expires = await db.scalar(text("""
            SELECT expires_at FROM erp_team.members WHERE user_id=:uid AND company_id=:cid
        """), {"uid": target, "cid": cid})
        response.update(code=code, expires_at=expires)
    await db.commit()
    return response


async def activate(db, email, code, password):
    if not re.fullmatch(r"[a-zA-Z0-9_-]{43}", code):
        raise HTTPException(400)
    # The database checks the digest and expiry again under a row lock.
    # No raw code or password is sent to PostgreSQL.
    credential = await asyncio.to_thread(hash_password, password)
    if not await db.scalar(text("SELECT erp_team.activate(:mail,:digest,:credential)"),
                           {"mail": email, "digest": _digest(code), "credential": credential}):
        raise HTTPException(400)

"""Hosted sign-in uses a second factor. Only sealed per-user secrets enter backups."""
import base64
import hmac
import os
import re
import secrets
import time

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from fastapi import HTTPException
from sqlalchemy import text


def cipher():
    return AESGCM(bytes.fromhex(os.environ["ERP_OTP_KEY"]))


def totp(secret, counter):
    # RFC 6238, standard authenticator app defaults (SHA-1, 6 digits, 30 seconds).
    digest = hmac.digest(secret, counter.to_bytes(8, "big"), "sha1")
    offset = digest[-1] & 15
    value = int.from_bytes(digest[offset:offset+4], "big") & 0x7fffffff
    return f"{value % 1000000:06d}"


def match(secret, otp, now):
    if not isinstance(otp, str) or not re.fullmatch(r"[0-9]{6}", otp):
        return None
    # Prefer the highest matching step so even a rare adjacent collision cannot be reused.
    steps = [n for n in range(now-1, now+2) if hmac.compare_digest(totp(secret, n), otp)]
    return max(steps) if steps else None


def validate_enrollment(otp_secret, otp):
    if not isinstance(otp_secret, str) or not re.fullmatch("[A-Z2-7]{32}", otp_secret):
        raise HTTPException(400)
    raw = base64.b32decode(otp_secret)
    counter = match(raw, otp, int(time.time()) // 30)
    if counter is None:
        raise HTTPException(400)
    return raw, counter


async def activate_otp(db, email, otp_secret, otp):
    raw, counter = validate_enrollment(otp_secret, otp)
    nonce = secrets.token_bytes(12)
    sealed = nonce + cipher().encrypt(nonce, raw, email.encode())
    if not await db.scalar(text("SELECT erp_team.enrol(:mail,:sealed,:counter)"),
                           {"mail": email, "sealed": sealed, "counter": counter}):
        raise HTTPException(409)


async def verify_otp(db, user, otp):
    checks = {"uid": user.id, "checked": user.password_hash}
    sealed = await db.scalar(text("SELECT erp_team.factor(:uid,:checked)"), checks)
    if not sealed:
        raise HTTPException(401)
    try:
        secret = cipher().decrypt(sealed[:12], sealed[12:], user.email.encode())
    except InvalidTag:
        raise HTTPException(401) from None
    counter = match(secret, otp, int(time.time()) // 30)
    if counter is None or not await db.scalar(text("SELECT erp_team.consume(:uid,:checked,:counter)"),
                                               {**checks, "counter": counter}):
        raise HTTPException(401)
    await db.commit()

"""Single hosted Office, with local-only PostgreSQL and a trusted Railway HTTPS edge."""
import argparse
import asyncio
import fcntl
import hmac
import json
import logging
import os
from pathlib import Path
import re
import signal
import socket
import sys

import uvicorn
from fastapi import HTTPException, Request

from app.release import Pilot, diagnose, migration_head, private_directory, validate_environment
from app.team_access import OfficeBoundary, valid_host
from scripts.first_db import LocalDB
from scripts.first_run import local_env, unpack, SetupError, _unique_pairs
from scripts.office_schedule import OfficeSchedule
from scripts.release_setup import provision


def require(ok):
    if not ok:
        raise RuntimeError("Unverified installation")


def configuration(env, testing):
    host = env.get("RAILWAY_PUBLIC_DOMAIN", "")
    key = env.get("ERP_SETUP_KEY", "")
    otp = env.get("ERP_OTP_KEY", "")
    require(valid_host(host) and host != "healthcheck.railway.app")
    require(re.fullmatch(r"[a-f0-9]{64}", otp) and len(set(otp)) >= 10)
    require(not key or (re.fullmatch(r"[\w-]{32,128}", key, re.ASCII) and
                        len(set(key)) >= 12 and key != otp))
    if testing:
        require(host == "test.up.railway.app")
        return host, key, otp, "127.0.0.1", 0
    require(env.get("RAILWAY_VOLUME_MOUNT_PATH") == "/data" and os.path.ismount("/data"))
    port = int(env["PORT"])
    require(1024 <= port <= 65535)
    return host, key, otp, "0.0.0.0", port


async def serve(database, setup_key, host, address, port, jobs):
    # No setup route exists in the desktop app. The hosted install secret is used
    # once, before the owner exists. Never send an installer URL to the browser.
    os.environ.update(DATABASE_URL=database.url(), ERP_DESKTOP_SPACE="office", ERP_TEAM_CLOUD="1")
    validate_environment(os.environ)
    from app.core.database import engine
    from app.main import app

    configured = database.configured()
    head = migration_head()
    require(not await diagnose(engine, head))
    require(configured or bool(setup_key))
    lock = asyncio.Lock()

    def schedule():
        os.environ.update(jobs.start())

    if configured:
        # Fail before exposing the login page if the wrong MFA key is attached.
        from app.cloud_auth import cipher
        from sqlalchemy import text
        async with engine.connect() as conn:
            mail, sealed = (await conn.execute(text("""
                SELECT email,erp_team.factor(id,password_hash) FROM public.users
                WHERE erp_team.session_version(id,password_hash)=0
            """))).one()
            require(sealed and len(cipher().decrypt(sealed[:12],sealed[12:],mail.encode())) == 20)
        schedule()

    @app.get("/api/v1/cloud/state", include_in_schema=False)
    async def state():
        return {"configured": configured}

    @app.post("/api/v1/cloud/setup", include_in_schema=False)
    async def setup(request: Request):
        nonlocal configured, setup_key
        async with lock:
            if configured:
                raise HTTPException(409)
            try:
                payload = json.loads(await request.body(), object_pairs_hook=_unique_pairs)
                if not isinstance(payload, dict):
                    raise ValueError
                key = payload.pop("setup_key", "")
                if not isinstance(key, str) or not key.isascii() or not hmac.compare_digest(key, setup_key):
                    raise HTTPException(400)
                factors = (payload.pop("otp_secret", None), payload.pop("otp", None))
                profile, password = unpack(payload)
            except (TypeError, ValueError, SetupError, RecursionError):
                raise HTTPException(422) from None
            from app.cloud_auth import validate_enrollment
            validate_enrollment(*factors)
            await provision(profile, password, database.url(owner=True), database.database,
                            office=True, factors=factors)
            configured, setup_key = True, None
            schedule()
            return {"ok": True}

    # Validate that all company entry points on this build check the signed-in user.
    from app.api.deps import get_current_user

    def protected(dep):
        return dep.call is get_current_user or any(protected(d) for d in dep.dependencies)

    company_routes = [
        route for group in app.routes
        for route in (group.effective_route_contexts() if hasattr(group, "effective_route_contexts") else (group,))
        if hasattr(route, "dependant") and route.path.startswith("/api/v1/companies/")
    ]
    require(company_routes and all(protected(route.dependant) for route in company_routes
                                  if not route.path.endswith("/panel")))
    try:
        config = uvicorn.Config(OfficeBoundary(Pilot(app, engine, head), host),
                                log_config=None, access_log=False, proxy_headers=False,
                                server_header=False, ws="none", workers=1, limit_concurrency=64,
                                timeout_keep_alive=5, timeout_graceful_shutdown=30)
        with socket.socket() as sock:
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            sock.bind((address, port))
            sock.listen()
            sock.setblocking(False)
            print(json.dumps({"status": "listening", "port": sock.getsockname()[1]}), flush=True)
            server = uvicorn.Server(config)
            await server.serve(sockets=[sock])
    finally:
        await engine.dispose()


def main():
    parser = argparse.ArgumentParser(allow_abbrev=False)
    parser.add_argument("--pg-bin", type=Path, required=True)
    parser.add_argument("--test-dir", type=Path)
    args = parser.parse_args()
    os.umask(0o077)
    testing = args.test_dir is not None
    host, key, otp, address, port = configuration(os.environ, testing)
    root = Path("/data/Office")
    if testing:
        holder = args.test_dir.resolve()
        require(holder.parent in (Path("/private/tmp"), Path("/tmp")) and holder.name.startswith("erpcloud"))
        private_directory(holder)
        root = holder / "Office"
        root.mkdir(mode=0o700, exist_ok=True)
    private_directory(root)
    os.environ.clear()
    os.environ.update(local_env(root))
    os.environ["ERP_OTP_KEY"] = otp
    logging.disable(logging.CRITICAL)
    # Uvicorn re-emits SIGTERM after serving, so have it unwind through the
    # shutdown path instead of terminating before PostgreSQL has stopped.
    signal.signal(signal.SIGTERM, signal.default_int_handler)
    with (root / ".cloud.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        db = LocalDB(root, args.pg_bin)
        jobs = OfficeSchedule(db)
        try:
            db.prepare()
            asyncio.run(serve(db, key, host, address, port, jobs))
        finally:
            jobs.close()
            db.stop()


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        pass
    except Exception as exc:
        # Never log a DSN, provisioning data, tokens, or validation input.
        print("ERP startup failed: " + type(exc).__name__, file=sys.stderr, flush=True)
        raise SystemExit(1) from None

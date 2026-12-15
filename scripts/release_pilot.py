"""Exercise initial setup, an actual local server and a restored copy on synthetic data only."""
from contextlib import contextmanager
import json
import os
from pathlib import Path
import secrets
import select
import stat
import subprocess
import sys

import httpx

from scripts import run_phase24_acceptance as base
from scripts.release_recovery import check_private, database_url, restored_database


def _access(run):
    for name in base.CHECKS:
        check = (run.root / f"scripts/check_{name}_access.sql").read_text(encoding="utf-8")
        issues = run.sql(f"access_{name}", "SET ROLE erp_user;\n" + check)
        base.require(not issues, f"Unexpected pilot grants in {name}")
    allowed = run.sql("no_role_writes", """
        SET ROLE erp_user;
        SELECT NOT EXISTS (
            SELECT FROM unnest(ARRAY['roles','role_permissions','permissions','user_roles',
                'user_companies','user_company_roles','users']) AS r(name)
            WHERE has_table_privilege(name,'DELETE,TRUNCATE,TRIGGER')
               OR has_any_column_privilege(name,'UPDATE,INSERT')
        ) AND current_user = 'erp_user'
    """)
    base.require(allowed == "t", "Runtime must not be able to assign roles")
    run.report["preflight"] = {name: 0 for name in base.CHECKS}
    run.report["no_role_writes"] = True


def _setup(run, password):
    # The isolated child imports the exported application, never the launching checkout.
    # The generated password goes through an anonymous pipe, never argv, a file or a log.
    code = """
import asyncio, json, os, sys
from pathlib import Path
from scripts.release_setup import load_profile, provision
profile = load_profile(Path('docs/release_setup.example.json'))
result = asyncio.run(provision(profile, sys.stdin.read(), os.environ['DATABASE_URL'], os.environ['PGDATABASE']))
print(json.dumps(result))
"""
    child = subprocess.run([sys.executable, "-B", "-c", code], cwd=run.root, env=run.env,
                           input=password, capture_output=True, timeout=90, text=True)
    base.require(child.returncode == 0, "Isolated initial setup failed")
    ids = json.loads(child.stdout)
    base.require(set(ids) == {"company_id", "user_id"} and
                 all(type(v) is int and v > 0 for v in ids.values()), "Initial setup did not return identities")
    return ids


@contextmanager
def _server(run):
    folder = Path(run.env["PGHOST"])
    sock = folder / "pilot.sock"
    base.require(not os.path.lexists(sock), "Private server path occupied")
    env = base.environment(run.root, folder)
    env.update(DATABASE_URL=database_url(folder, run.env["PGDATABASE"], base.RUNTIME),
               ERP_RELEASE_PROFILE="pilot")
    command = [sys.executable, "-B", "-m", "scripts.release_server"]
    check = subprocess.run([*command, "--check"], cwd=run.root, env=env, text=True,
                           capture_output=True, timeout=60)
    base.require(check.returncode == 0 and json.loads(check.stdout) == {"status": "ready"},
                 "Pilot server check failed")
    process = subprocess.Popen([*command, "--socket", str(sock)], cwd=run.root, env=env,
                               stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                               stderr=subprocess.DEVNULL, text=True)
    try:
        base.require(select.select([process.stdout], [], [], 60)[0], "Pilot startup timeout")
        ready = process.stdout.readline()
        base.require(ready and json.loads(ready) == {"status": "listening", "transport": "unix"},
                     "Pilot server unavailable")
        info = sock.lstat()
        base.require(stat.S_ISSOCK(info.st_mode) and info.st_uid == os.geteuid()
                     and stat.S_IMODE(info.st_mode) == 0o600, "Insecure pilot socket")
        with httpx.Client(transport=httpx.HTTPTransport(uds=str(sock), trust_env=False),
                          base_url="http://localhost", timeout=15, trust_env=False) as client:
            yield client
    finally:
        if process.poll() is None:
            process.terminate()
        try:
            process.wait(timeout=20)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait(timeout=10)
        finally:
            process.stdout.close()
        base.require(process.returncode == 0 and not os.path.lexists(sock), "Pilot did not close cleanly")


def _request(client, method, path, status=200, **kwargs):
    response = client.request(method, path, **kwargs)
    base.require(response.status_code == status, f"Pilot {method} {path} unexpected HTTP {response.status_code}")
    base.require(response.headers.get("cache-control") == "no-store", "Missing pilot cache protection")
    return response.json()


def _visit(run, ids, foreign, password, previous_token=None):
    cid = ids["company_id"]
    company = f"/api/v1/companies/{cid}"
    with _server(run) as client:
        base.require(_request(client, "GET", "/ready") == {"status": "ready"}, "Unready pilot")
        _request(client, "POST", "/api/v1/auth/register", 404, json={})
        _request(client, "GET", "/api/v1/auth/me", 401)
        if previous_token:
            _request(client, "GET", "/api/v1/auth/me", 401, headers={"Authorization": "Bearer " + previous_token})
        login = _request(client, "POST", "/api/v1/auth/login",
                         json={"email": "owner@example.com", "password": password})
        token = login["access_token"]
        base.require(token and token != previous_token, "Expected new session")
        client.headers["Authorization"] = "Bearer " + token
        me = _request(client, "GET", "/api/v1/auth/me")
        base.require(me["id"] == ids["user_id"] and me["is_active"], "Wrong initial user")
        companies = _request(client, "GET", "/api/v1/companies/")
        base.require([c["id"] for c in companies] == [cid], "Unexpected company access")
        _request(client, "GET", f"/api/v1/companies/{foreign}", 403)
        base.require(_request(client, "GET", company) == companies[0], "Company mismatch")
        if not previous_token:
            saved = _request(client, "POST", company + "/counterparties", 201,
                             json={"name": "Пілотний покупець", "edrpou": "00000003",
                                   "counterparty_type": "customer"})
            base.require(saved["edrpou"] == "00000003", "Counterparty not saved")
        rows = {kind: sorted(_request(client, "GET", company + "/" + kind), key=lambda r: r["id"])
                for kind in ("products", "warehouses", "counterparties")}
        base.require([r["sku"] for r in rows["products"]] == ["T-01"]
                     and [r["name"] for r in rows["warehouses"]] == ["Основний склад"]
                     and [r["edrpou"] for r in rows["counterparties"]] == ["00000002", "00000003"],
                     "Unexpected pilot directories")
    run.report["server"] = dict(check=True, private_socket=True, login=True, cross_company_denied=True,
                                public_registration_blocked=True, previous_token_rejected=bool(previous_token),
                                counts={kind: len(values) for kind, values in rows.items()}, shutdown=True)
    return token, (me, companies, rows)


def rehearse(source):
    """Call from a Run.tests() method while its private PostgreSQL is running."""
    out = source.out / "pilot"
    out.mkdir(mode=0o700)
    report = source.report["pilot"] = {"status": "STOP", "steps": []}
    # Keep the original cluster identity log separate from the new database's identity.
    original = out / "source"
    original.mkdir(mode=0o700)
    report["source"] = {"steps": []}
    bootstrap = base.Run(source.root, original, source.env.copy(), report["source"])
    check_private(bootstrap)
    folder = Path(source.env["PGHOST"])
    name = "erp_r3_copy_" + secrets.token_hex(8)
    base.require(name != source.env["PGDATABASE"], "Expected independent pilot database")
    bootstrap.sql("create_pilot", f'CREATE DATABASE "{name}" OWNER {base.OWNER} TEMPLATE template0;',
                  database="postgres")
    env = base.environment(source.root, folder)
    env.update(PGHOST=str(folder), PGDATABASE=name, PGPORT=base.PORT, PGUSER=base.OWNER,
               PGPASSFILE=str(folder / "empty-passfile"), PGCONNECT_TIMEOUT="4", RUN_POSTGRES_E2E="1",
               DATABASE_URL=database_url(folder, name, base.OWNER))
    p = base.Run(source.root, out, env, report)
    base.require(check_private(p) == base.OWNER, "Incorrect pilot database owner")
    p.migration("pilot_upgrade", "upgrade", "head")
    base.require(p.sql("pilot_head", "SELECT version_num FROM alembic_version") == base.PG_HEAD,
                 "Wrong pilot migration head")
    grants = (p.root / "scripts/release_pilot.sql").read_text(encoding="utf-8")
    p.sql("pilot_grants", grants)
    _access(p)
    password = secrets.token_urlsafe(34)
    ids = _setup(p, password)
    foreign = p.sql("foreign_company", """
        INSERT INTO companies(name,is_active,created_at,inventory_valuation_method)
        VALUES ('Other synthetic tenant',true,'2025-01-01','fifo') RETURNING id""")
    base.require(foreign.isdecimal() and int(foreign) != ids["company_id"], "Missing second tenant")
    token, before = _visit(p, ids, foreign, password)
    report.update(setup_verified=True, counterparty_created=True)
    with restored_database(p, "pilot_recovery", base.OWNER) as clone:
        _access(clone)
        _, after = _visit(clone, ids, foreign, password, token)
        base.require(before == after, "Application data changed during recovery")
    report.update(status="PASS", matching_application_data=True, synthetic_only=True)

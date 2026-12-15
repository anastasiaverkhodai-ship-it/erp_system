"""Two real desktop clients, invitation lifecycle and PostgreSQL on synthetic Office data only."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from hashlib import sha256
import json
import os
from pathlib import Path
import re
import secrets
import shutil
import subprocess
from threading import Barrier

import httpx

from scripts.first_db import LocalDB
from scripts.office_backup import restore_backup
from tests.test_office_backup import client as restored_client
from tests.test_office_browser import install, query


TEAM = "companies/1/team"
INVITE = TEAM + "/invite"
ACCEPT = "team/activate"
LOGIN = "auth/login"
STAFF = "employee@example.com"


def profile(email=STAFF, role="manager"):
    return dict(first_name="Ірина", last_name="Приклад", email=email, role=role)


def activation(code, email=STAFF):
    password = secrets.token_urlsafe(27)
    return dict(email=email, code=code, password=password, confirmation=password)


def credentials(data):
    return {"email": data["email"], "password": data["password"]}


def issue(response):
    assert response.status_code == 200
    data = response.json()
    assert data["ok"] and re.fullmatch(r"[-a-zA-Z0-9_]{43,}", data["code"])
    remaining = datetime.fromisoformat(data["expires_at"]) - datetime.now(timezone.utc)
    assert timedelta(hours=23, minutes=59) <= remaining <= timedelta(days=1, seconds=1)
    return data["code"]


def person(api, email=STAFF):
    member, = [m for m in query(api, "team")["members"] if m["email"] == email]
    return member


@contextmanager
def anonymous(api):
    with httpx.Client(base_url=api.base_url, timeout=60, trust_env=False) as session:
        yield session


@contextmanager
def signed_in(api, data):
    with anonymous(api) as session:
        login = session.post(LOGIN, json=credentials(data))
        assert login.status_code == 200
        auth = login.json()
        session.headers["Authorization"] = "Bearer " + auth["access_token"]
        assert session.get("auth/me").json()["email"] == data["email"]
        yield session


def enroll(api, email=STAFF, role="manager"):
    code = issue(api.post(INVITE, json=profile(email, role)))
    data = activation(code, email)
    with anonymous(api) as session:
        result = session.post(ACCEPT, json=data)
        assert result.status_code == 200 and result.json() == {"ok": True}
    return data


def together(*jobs):
    barrier = Barrier(len(jobs))

    def run(job):
        barrier.wait(timeout=20)
        return job()

    with ThreadPoolExecutor(max_workers=len(jobs)) as pool:
        return list(pool.map(run, jobs))


def isolated(root):
    assert root.parent == Path("/private/tmp") and root.name.startswith("wiz")
    database = LocalDB(root / "Office", Path(shutil.which("pg_ctl")).parent)
    assert database._load() == "ready"
    database._verify()
    return database


def test_private_invitations_expiry_and_reissue():
    with install() as (owner, _, admin, root), anonymous(owner) as guest:
        empty = query(owner, "team")
        assert empty["members"] == []
        assert {r["name"] for r in empty["roles"]} == {"accountant", "director", "manager", "seller"}
        for role in empty["roles"]:
            rights = set(role["permissions"])
            assert rights and not rights.intersection({"companies.update", "companies.create"})
            assert not any(p.startswith(("users.", "mapping_review.")) for p in rights)
        assert guest.get(TEAM).status_code == 401
        assert guest.post(INVITE, json=profile()).status_code == 401
        assert owner.post("companies/2/team/invite", json=profile()).status_code == 403
        assert owner.post(INVITE, json=profile(admin["email"])).status_code == 409
        for role in ("admin", "payroll_deduction_rule_reviewer"):
            assert owner.post(INVITE, json=profile(role=role)).status_code == 422
        assert owner.post(INVITE, json={**profile(), "is_admin": True}).status_code == 422
        assert not query(owner, "team")["members"]

        first = issue(owner.post(INVITE, json=profile()))
        assert owner.post(INVITE, json=profile(STAFF.upper())).status_code == 409
        item = person(owner)
        assert item["status"] == "pending" and item["role"] == "manager"
        assert first not in owner.get(TEAM).text
        database = isolated(root)
        row = database._sql("SELECT code_digest FROM erp_team.members", database.database)
        assert row == sha256(first.encode()).hexdigest()
        assert database._sql("""
            SELECT bool_and(NOT has_table_privilege('erp_user', rel, 'INSERT,UPDATE,DELETE,TRUNCATE'))
                   AND NOT has_column_privilege('erp_user','erp_team.members','code_digest','SELECT')
            FROM unnest(ARRAY['users','user_companies','user_company_roles','user_roles',
                              'erp_team.members','erp_team.events']) AS rel
        """, database.database) == "t"

        data = activation(first)
        for invalid, expected in (
            (dict(data, password="short", confirmation="short"), 422),
            (dict(data, confirmation=secrets.token_urlsafe(27)), 422),
            (dict(data, email="other@example.com"), 400),
            (dict(data, code=secrets.token_urlsafe(32)), 400),
        ):
            denied = guest.post(ACCEPT, json=invalid)
            assert denied.status_code == expected
            assert all(invalid[key] not in denied.text for key in ("password", "code"))
        database._sql("""
            UPDATE erp_team.members SET expires_at = clock_timestamp() - interval '1 minute'
        """, database.database)
        assert person(owner)["status"] == "expired"
        assert guest.post(ACCEPT, json=data).status_code == 400
        path = f"{TEAM}/{item['id']}"
        renewed = issue(owner.post(path, json={"action": "reissue"}))
        assert renewed != first
        assert guest.post(ACCEPT, json=data).status_code == 400
        assert owner.post(path, json={"action": "block"}).status_code == 200
        assert guest.post(ACCEPT, json=activation(renewed)).status_code == 400
        assert person(owner)["status"] == "blocked"


def test_concurrent_invite_and_activation_are_single_use():
    with install() as (owner, _, _, root), anonymous(owner) as guest:
        attempts = together(*(lambda: owner.post(INVITE, json=profile()) for _ in range(2)))
        assert sorted(r.status_code for r in attempts) == [200, 409]
        code = issue(next(r for r in attempts if r.status_code == 200))
        options = [activation(code), activation(code)]
        results = together(*(lambda payload=data: guest.post(ACCEPT, json=payload) for data in options))
        assert sorted(r.status_code for r in results) == [200, 400]
        good, = [i for i in range(2) if results[i].status_code == 200]
        assert guest.post(ACCEPT, json=options[good]).status_code == 400
        assert guest.post(LOGIN, json=credentials(options[1 - good])).status_code == 401
        with signed_in(owner, options[good]) as user:
            assert query(user, "desk")["roles"] == ["manager"]
        assert person(owner)["status"] == "active"
        audit = query(owner, "team")["events"]
        assert sorted(e["action"] for e in audit if e["email"] == STAFF) == ["activate", "invite"]
        database = isolated(root)
        assert database._sql("""
            SELECT (SELECT count(*) FROM users),
                   (SELECT count(*) FROM user_companies),
                   (SELECT count(*) FROM user_company_roles WHERE is_active),
                   (SELECT count(*) FROM user_roles),
                   (SELECT count(*) FROM erp_team.members WHERE code_digest IS NOT NULL)
        """, database.database) == "2|2|2|0|0"


def test_employee_boundaries_parallel_operations_and_role_replacement():
    with install() as (owner, _, admin, root):
        data = enroll(owner)
        colleague = enroll(owner, email="colleague@example.com", role="director")
        employee = person(owner)
        path = f"{TEAM}/{employee['id']}"
        assert owner.post(path, json={"action": "role", "role": "admin"}).status_code == 422
        assert owner.post("companies/1/users/", json={"email": STAFF, "role": "admin"}).status_code == 403
        assert owner.patch(f"companies/1/users/{employee['id']}/role", json={"role": "admin"}).status_code == 403
        assert owner.delete(f"companies/1/users/{employee['id']}").status_code == 403
        assert owner.post(f"{TEAM}/1", json={"action": "block"}).status_code in (403, 409)
        assert owner.get("auth/me").json()["email"] == admin["email"]
        with signed_in(owner, data) as manager, signed_in(owner, colleague) as director:
            for worker in (manager, director):
                assert [c["id"] for c in worker.get("companies/").json()] == [1]
                rights = query(worker, "desk")
                assert not rights.get("office_copies") and not rights["assignable"]
                assert worker.get(TEAM).status_code == 403
                assert worker.post(INVITE, json=profile("new@example.com")).status_code == 403
                assert worker.post(path, json={"action": "block"}).status_code == 403
                assert worker.get("companies/2/products").status_code == 403
                assert worker.get("companies/1/office-copies").status_code == 403
                assert worker.post("companies/1/office-copies").status_code == 403

            product = dict(name="Перевірка запису", sku="TEAM-1", base_uom_code="pcs")
            created = together(
                lambda: manager.post("companies/1/products", json=product),
                lambda: director.post("companies/1/products", json=dict(product, sku="TEAM-2")),
            )
            assert [r.status_code for r in created] == [201, 201]
            for worker in (manager, director, owner):
                assert {r["sku"] for r in query(worker, "products")} == {"TEAM-1", "TEAM-2"}
            reply = owner.post(path, json={"action": "role", "role": "seller"})
            assert reply.status_code == 200 and reply.json() == {"ok": True}
            assert manager.get("auth/me").status_code == 401
            assert manager.post("companies/1/products", json=dict(product, sku="TEAM-3")).status_code == 401
            assert director.get("auth/me").status_code == 200

        with signed_in(owner, data) as seller:
            rights = query(seller, "desk")
            assert rights["roles"] == ["seller"]
            assert "products.read" in rights["permissions"] and "products.create" not in rights["permissions"]
            assert len(query(seller, "products")) == 2
            assert seller.post("companies/1/products", json=dict(product, sku="TEAM-3")).status_code == 403
        database = isolated(root)
        assert database._sql("""
            SELECT (SELECT count(*) FROM products), r.name FROM user_company_roles ucr
            JOIN users u ON ucr.user_id = u.id JOIN roles r ON r.id=ucr.role_id
            WHERE u.email='employee@example.com' AND ucr.is_active
        """, database.database) == "2|seller"


def test_reissue_block_and_restore_preserve_history_and_revoke_sessions():
    with install() as (owner, _, admin, root), anonymous(owner) as guest:
        data = enroll(owner, role="accountant")
        target = person(owner)["id"]
        path = f"{TEAM}/{target}"
        with signed_in(owner, data) as first, signed_in(owner, data) as second:
            reset = issue(owner.post(path, json={"action": "reissue"}))
            assert person(owner)["status"] == "pending"
            assert guest.post(LOGIN, json=credentials(data)).status_code in (401, 403)
            assert first.get("auth/me").status_code == second.get("auth/me").status_code == 401
            rotated = activation(reset)
            assert guest.post(ACCEPT, json=rotated).status_code == 200
            assert first.get("auth/me").status_code == 401
            assert guest.post(LOGIN, json=credentials(data)).status_code == 401
        with signed_in(owner, rotated) as current:
            assert owner.post(path, json={"action": "block"}).status_code == 200
            assert person(owner)["status"] == "blocked"
            assert current.get("companies/").status_code == 401
            assert guest.post(LOGIN, json=credentials(rotated)).status_code in (401, 403)
            reopened = activation(issue(owner.post(path, json={"action": "reissue"})))
            assert guest.post(ACCEPT, json=reopened).status_code == 200
            assert current.get("auth/me").status_code == 401
            assert guest.post(LOGIN, json=credentials(rotated)).status_code == 401
        with signed_in(owner, reopened) as worker:
            assert query(worker, "desk")["roles"] == ["accountant"]
        state = query(owner, "team")
        member, = state["members"]
        assert member["id"] == target and member["status"] == "active"
        assert sorted(e["action"] for e in state["events"]) == [
            "activate", "activate", "activate", "block", "invite", "reissue", "reissue"
        ]
        for details in (rotated, reopened, data):
            assert all(details[key] not in json.dumps(state) for key in ("password", "code"))

        office = root / "Office"
        snapshot = query(owner, "office-copies", {})
        destination = root / "verified"
        destination.mkdir(mode=0o700)
        pg_bin = Path(shutil.which("pg_ctl")).parent
        restored = restore_backup(office / "Backups" / snapshot["filename"], office / "recovery.key",
                                  destination / "Office", pg_bin)
        try:
            restored.prepare()
            with restored_client(restored) as api, signed_in(api, admin) as reviewer:
                assert query(reviewer, "team") == state
                assert api.post(LOGIN, json=credentials(data)).status_code == 401
                assert api.post(ACCEPT, json=reopened).status_code == 400
                with signed_in(api, reopened) as worker:
                    assert query(worker, "desk")["roles"] == ["accountant"]
        finally:
            restored.stop()


BROWSER = r"""
const assert=require("node:assert/strict"), fs=require("node:fs"), path=require("node:path");
const { chromium }=require("playwright");
const {url, credentials, worker}=JSON.parse(fs.readFileSync(0,"utf8"));
let step="start";
(async()=>{
 const browser=await chromium.launch({executablePath:process.env.ERP_TEST_CHROMIUM || undefined,
   headless:true,chromiumSandbox:true,args:["--disable-background-networking"]});
 try {
  const errors=[];
  async function tab() {
    const page=await browser.newPage({locale:"uk-UA",serviceWorkers:"block"});
    page.setDefaultTimeout(18000);
    page.on("pageerror", e=>errors.push(e.name));
    await page.route("**/*",route=>new URL(route.request().url()).origin===new URL(url).origin ?
      route.continue():route.abort());
    await page.goto(url);
    return page;
  }
  async function shot(page,name,width=1350,height=900) {
    step="layout "+name;
    await page.setViewportSize({width,height});
    await page.evaluate(()=>document.fonts.ready);
    assert(await page.evaluate(()=>document.documentElement.scrollWidth<=innerWidth+1));
    const folder=process.env.ERP_TEST_TEAM_PREVIEW;
    if(folder) fs.writeFileSync(path.join(folder,name+".png"),
       await page.screenshot({animations:"disabled"}),{flag:"wx",mode:0o600});
  }
  async function login(page,account) {
    await page.fill("#email",account.email);
    await page.fill("#password",account.password);
    await page.click("#login button.primary");
    await page.locator('[data-module="home"]').waitFor();
  }
  const owner=await tab(), staff=await tab();
  step="invite";
  await login(owner,credentials);
  await owner.click('[data-module="admin"]');
  await owner.click('[data-view="users"]');
  await owner.click("#team-invite");
  await owner.fill("#team-first",worker.first_name);
  await owner.fill("#team-last",worker.last_name);
  await owner.fill("#team-email",worker.email);
  await owner.selectOption("#team-role",worker.role);
  assert.equal(await owner.locator('#team-role [value="admin"]').count(),0);
  await owner.locator("#dialog .team-grants[open]").waitFor();
  await owner.click("#team-submit");
  const code=await owner.locator("#team-code").inputValue();
  assert(code.length>=43);
  await owner.click("#team-done");
  const row=state=>owner.locator('[data-team-state="'+state+'"]').filter({hasText:worker.email});
  await row("pending").waitFor();
  assert.equal(await owner.locator("#team-code").count(),0);
  await staff.click("#team-accept");
  await shot(staff,"team-activation",390,844);
  step="accept";
  await staff.fill("#accept-email",worker.email);
  await staff.fill("#accept-code",code);
  await staff.fill("#accept-password",worker.password);
  await staff.fill("#accept-confirm",worker.password+"2");
  await staff.click("#accept-submit");
  await staff.getByText("Паролі не збігаються.").waitFor();
  await staff.fill("#accept-confirm",worker.password);
  await staff.click("#accept-submit");
  await staff.locator("#login").waitFor();
  assert.equal(await staff.inputValue("#email"),worker.email);
  assert.equal(await staff.inputValue("#accept-code"),"");
  assert.equal(await staff.inputValue("#accept-password"),"");
  assert.equal(staff.url(),url);
  step="employee login";
  await staff.setViewportSize({width:1350,height:900});
  await login(staff,worker);
  await staff.click('[data-module="admin"]');
  await staff.locator('[data-view="rights"]').waitFor();
  assert.equal(await staff.locator('[data-view="users"], [data-view="copies"], #team-invite').count(),0);
  await owner.click("#refresh");
  await row("active").waitFor();
  await shot(owner,"team");
  await shot(owner,"team-mobile",390,844);
  await owner.setViewportSize({width:1350,height:900});
  step="replace role";
  await row("active").locator('[data-team-action="role"]').click();
  await owner.selectOption("#team-role","accountant");
  await owner.click("#team-submit");
  await row("active").getByText("Бухгалтер",{exact:true}).waitFor();
  await staff.click("#refresh");
  await staff.locator("#login").waitFor();
  await login(staff,worker);
  await staff.locator("#account").getByText("Бухгалтер",{exact:true}).waitFor();
  step="block";
  await row("active").locator('[data-team-action="block"]').click();
  await owner.click("#team-submit");
  await row("blocked").waitFor();
  await staff.click("#refresh");
  await staff.locator("#login").waitFor();
  await owner.locator(".team-history summary").click();
  await owner.locator(".team-history").getByText("Доступ заблоковано",{exact:true}).waitFor();
  assert.deepEqual(errors,[]);
  await owner.click("#exit");
 } finally {await browser.close();}
})().catch(err=>{console.error(step,err.name,err.stack.match(/\[eval\]:\d+/)?.[0]||"");process.exitCode=1;});
"""


def test_admin_and_employee_browsers():
    with install() as (owner, url, admin, _):
        worker = dict(profile(), password=secrets.token_urlsafe(27))
        case = json.dumps(dict(url=url, credentials=admin, worker=worker))
        env = {k: os.environ[k] for k in ("PATH", "HOME", "TMPDIR", "LANG", "NODE_PATH",
                                         "ERP_TEST_CHROMIUM", "ERP_TEST_TEAM_PREVIEW") if k in os.environ}
        result = subprocess.run(["node", "-e", BROWSER], input=case, capture_output=True,
                                env=env, text=True, timeout=165)
        assert result.returncode == 0, result.stderr[-250:]
        entry = person(owner)
        assert entry["status"] == "blocked" and entry["role"] == "accountant"
        assert sorted(e["action"] for e in query(owner, "team")["events"]) == [
            "activate", "block", "invite", "role"
        ]

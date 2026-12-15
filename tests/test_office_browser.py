"""Integrated private desktop onboarding, backup barriers, browser posting and recovery."""
from contextlib import contextmanager
import json
import os
from pathlib import Path
import secrets
import shutil
import subprocess
import tempfile
from urllib.parse import urlsplit

import httpx
import pytest

from scripts.office_backup import restore_backup
from tests.test_first_run_browser import launcher


@contextmanager
def install():
    root = Path(tempfile.mkdtemp(prefix="wiz", dir="/private/tmp")).resolve()
    env = {k: os.environ[k] for k in ("PATH","HOME","TMPDIR","LANG") if k in os.environ}
    credentials = dict(email="office@example.com", password=secrets.token_urlsafe(27))
    company = dict(name="Перевірка залишків", edrpou="00000001", salary_payment_day=5)
    try:
        with launcher(root, env) as link:
            parsed = urlsplit(link)
            origin = "http://" + parsed.netloc
            profile = dict(owner=dict(first_name="Тест", last_name="Приклад", email=credentials["email"]),
                           company=company, password=credentials["password"], confirmation=credentials["password"])
            result = httpx.post(origin + "/setup", json=profile, trust_env=False, timeout=90,
                                headers={"Origin":origin, "X-ERP-Setup":parsed.fragment})
            assert result.status_code == 200
            url = result.json()["url"]
            assert url.startswith("http://127.0.0.1:") and url.endswith("/app")
            with httpx.Client(base_url=url.removesuffix("app")+"api/v1/", trust_env=False, timeout=90) as api:
                assert api.get("companies/1/office-copies").status_code == 401
                login = api.post("auth/login",json=credentials)
                assert login.status_code == 200
                api.headers["Authorization"] = "Bearer " + login.json()["access_token"]
                assert api.get("companies/2/office-copies").status_code == 403
                assert api.post("companies/2/office-copies").status_code == 403
                yield api, url, credentials, root
    finally:
        if not any(root.rglob("postmaster.pid")):
            shutil.rmtree(root)


def query(api, path, body=None):
    response = api.request("POST" if body is not None else "GET",
                           "companies/1/"+path, **({"json":body} if body is not None else {}))
    assert response.status_code in (200, 201), (path, response.status_code)
    return response.json()


def test_broken_key_refuses_post_and_recovery_unblocks():
    with install() as (api, _, _, root):
        initial = query(api, "office-copies")
        assert initial["count"] == 1 and initial["last_at"] and initial["next_at"]
        overview = query(api, "opening-wizard")
        ids = {x["code"]: x["id"] for x in overview["accounts"]}
        body = dict(description="ОСВ 2025", opening_date="2025-12-31", source_debit="150.10",
                    source_credit="150.10", open_period=True, lines=[
                        dict(account_id=ids["311"], debit="150.10"), dict(account_id=ids["40"], credit="150.10")])
        preview = query(api, "opening-wizard/preview", body)
        assert not preview["errors"] and preview["token"]
        confirmation = dict(body, confirm=True, token=preview["token"])
        key = root / "Office/recovery.key"
        lost = key.with_name("safe-key")
        key.rename(lost)
        try:
            assert api.get("companies/1/office-copies").status_code == 503
            blocked = query(api, "opening-wizard/post", confirmation)
            assert not blocked["posted_id"] and "резервну копію" in str(blocked["errors"])
            unchanged = query(api, "opening-wizard")
            assert not unchanged["history"] and not unchanged["periods"] and not key.exists()
        finally:
            lost.rename(key)
        assert query(api, "office-copies")["failed"]
        saved = query(api, "opening-wizard/post", confirmation)
        assert saved["posted_id"]
        assert query(api, "opening-wizard/post", confirmation)["posted_id"] == saved["posted_id"]
        final = query(api, "office-copies")
        assert final["count"] == 3 and not final["failed"]
        assert len(query(api, "opening-wizard")["history"]) == 1


BROWSER = r"""
const assert=require("node:assert/strict"), fs=require("node:fs"), path=require("node:path");
const { chromium }=require("playwright");
const {url, credentials, lines}=JSON.parse(fs.readFileSync(0,"utf8"));
let step="start";
(async()=>{
 const browser=await chromium.launch({executablePath:process.env.ERP_TEST_CHROMIUM || undefined,
   headless:true,chromiumSandbox:true,args:["--disable-background-networking"]});
 try {
  const page=await browser.newPage({locale:"uk-UA",serviceWorkers:"block"});
  page.setDefaultTimeout(18000);
  const errors=[];
  page.on("pageerror", e=>errors.push(e.name));
  await page.route("**/*",route=>new URL(route.request().url()).origin===new URL(url).origin ?
    route.continue():route.abort());
  const id=name=>page.locator("#"+name);
  async function tab(mod,view){
    await page.locator('[data-module="'+mod+'"]').click();
    await page.locator('[data-view="'+view+'"]').click();
  }
  async function shot(name,width=1350,height=900){
    step="layout "+name;
    await page.setViewportSize({width,height});
    await page.evaluate(()=>document.fonts.ready);
    assert(await page.evaluate(()=>document.documentElement.scrollWidth<=innerWidth+1));
    const folder=process.env.ERP_TEST_OFFICE_PREVIEW;
    if(folder) fs.writeFileSync(path.join(folder,name+".png"),
       await page.screenshot({fullPage:true,animations:"disabled"}),{flag:"wx",mode:0o600});
  }
  await page.goto(url);
  await id("email").fill(credentials.email);
  await id("password").fill(credentials.password);
  await page.locator("#login button").click();
  step="copy tab";
  await tab("admin","copies");
  await page.locator('[data-copies="1"]').waitFor();
  await id("copy-create").click();
  await page.locator('[data-copies="2"]').waitFor({timeout:60000});
  await shot("copies");
  await shot("copies-small",390,844);
  await page.setViewportSize({width:1350,height:900});
  step="ledger input";
  await tab("ledger","opening");
  await id("ob-date").fill("2025-12-31");
  await id("ob-period").check();
  await id("ob-source").fill("Відомість № 1 · навчальні дані");
  await id("ob-debit").fill("150,02");
  await id("ob-credit").fill("150,01");
  for(let i=0;i<lines.length;i++){
    if(i>1) await id("ob-add-line").click();
    const row=page.locator('[data-ob="line"]').nth(i);
    const [account,side,value]=lines[i];
    await row.locator("select").selectOption(String(account));
    await row.locator('[name="'+side+'"]').fill(value);
  }
  await shot("ledger");
  await shot("ledger-small",390,844);
  await page.setViewportSize({width:1350,height:900});
  step="stock and debt";
  await id("ob-details").click();
  await id("ob-add-stock").click();
  const stock=page.locator('[data-ob="stock"]');
  for(const name of ["warehouse_id","product_id"]) await stock.locator('[name="'+name+'"]').selectOption("1");
  await stock.locator('[name="quantity"]').fill("2");
  await stock.locator('[name="unit_cost"]').fill("10,0025");
  await id("ob-add-debt").click();
  const debt=page.locator('[data-ob="debt"]');
  await debt.locator('[name="item_type"]').selectOption("receivable");
  await debt.locator('[name="counterparty_id"]').selectOption("1");
  for(const [name,value] of Object.entries({amount:"30",reference:"Рахунок 001",document_date:"2025-12-01",due_date:"2026-01-02"}))
    await debt.locator('[name="'+name+'"]').fill(value);
  await shot("detail");
  step="mismatch";
  await id("ob-preview").click();
  await page.locator('[data-matched="false"]').waitFor();
  assert.equal(await id("ob-post").count(),0);
  await id("ob-edit").click();
  await id("ob-debit").fill("150,01");
  await id("ob-details").click();
  await id("ob-preview").click();
  step="check";
  await id("ob-confirm").waitFor();
  assert(await id("ob-post").isDisabled());
  await shot("check");
  await shot("check-small",390,844);
  await page.setViewportSize({width:1350,height:900});
  await id("ob-confirm").check();
  const result=page.waitForResponse(r=>r.url().endsWith("/opening-wizard/post"),{timeout:100000});
  await id("ob-post").click();
  step="post";
  const response=await result;
  assert.equal(response.status(),200);
  assert((await response.json()).posted_id);
  const history=page.locator('[data-ob="history"]');
  await history.waitFor();
  assert((await history.innerText()).includes("Звірено"));
  assert.equal(await id("ob-post").count(),0);
  await shot("saved");
  step="automatic copies";
  await tab("admin","copies");
  await page.locator('[data-copies="4"]').waitFor({timeout:60000});
  assert.deepEqual(errors,[]);
  await id("exit").click();
 } finally {await browser.close();}
})().catch(err=>{console.error(step,err.name,err.stack.match(/\[eval\]:\d+/)?.[0]||"");process.exitCode=1;});
"""


def test_mixed_opening_and_recovery_in_browser():
    with install() as (api, url, credentials, root):
        query(api, "warehouses", dict(name="Тестовий склад"))
        query(api, "products", dict(name="Матеріал", sku="Т-01", base_uom_code="pcs"))
        query(api, "counterparties", dict(name="Контрагент", edrpou="00000002", counterparty_type="both"))
        overview = query(api, "opening-wizard")
        ids = {x["code"]: x["id"] for x in overview["accounts"]}
        lines = [(ids["311"], "debit", "100"), (ids["281"], "debit", "20,01"),
                 (ids["361"], "debit", "30"), (ids["40"], "credit", "150,01")]
        env = {k:os.environ[k] for k in ("PATH","HOME","TMPDIR","LANG","NODE_PATH",
                                        "ERP_TEST_CHROMIUM","ERP_TEST_OFFICE_PREVIEW") if k in os.environ}
        case = json.dumps(dict(url=url,credentials=credentials,lines=lines))
        result = subprocess.run(["node","-e",BROWSER],input=case,capture_output=True,env=env,text=True,timeout=185)
        assert result.returncode == 0, result.stderr[-250:]
        entry, = query(api, "opening-wizard")["history"]
        assert entry["matched"] and entry["credit"] == "150.01" and len(entry["lines"]) == 4
        last = query(api, "office-copies")
        assert last["count"] == 4
        office = root / "Office"
        files = sorted((office / "Backups").glob("*.erpbackup"))
        assert len(files) == 4 and files[-1].name == last["filename"]
        pg_bin = Path(shutil.which("pg_ctl")).parent
        for index, archive in enumerate(files[-2:]):
            directory = root / ("restore" + str(index))
            directory.mkdir(mode=0o700)
            restored = restore_backup(archive, office/"recovery.key", directory/"Office", pg_bin)
            try:
                restored.prepare()
                counts = restored._sql("""SELECT (SELECT count(*) FROM opening_balances),
                    (SELECT count(*) FROM stock_lots), (SELECT count(*) FROM counterparty_open_items),
                    (SELECT count(*) FROM accounting_periods)""",restored.database)
                assert counts == "|".join([str(index)]*4)
            finally:
                restored.stop()

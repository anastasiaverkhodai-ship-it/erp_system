"""Private first-run rehearsal with a real browser, fresh PostgreSQL and a cold restart.

Use NODE_PATH and ERP_TEST_CHROMIUM as for the desk browser suite.
ERP_TEST_FIRST_PREVIEW optionally points to a new private screenshot directory.
"""
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
import json
import os
from pathlib import Path
import re
import secrets
import selectors
import shutil
import subprocess
import sys
import tempfile
from threading import Barrier
import unittest

import httpx

ROOT = Path(__file__).resolve().parents[1]
# Only selectors and synthetic data are passed through Node. The one-time link
# and test password travel over stdin, never in arguments or browser logs.
BROWSER = r"""
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const { chromium } = require("playwright");
const { link, password, restart } = JSON.parse(fs.readFileSync(0, "utf8"));
const { origin, hash } = new URL(link);
const preview = process.env.ERP_TEST_FIRST_PREVIEW;
const company = { name:"ТОВ «Тестовий приклад»", edrpou:"00000001", salary_payment_day:5 };
const owner = { first_name:"Тест", last_name:"Адміністратор", email:"test.owner@example.com" };
let stage = "browser start";

(async () => {
  const browser = await chromium.launch({ executablePath:process.env.ERP_TEST_CHROMIUM || undefined,
    headless:true, chromiumSandbox:true, args:["--disable-background-networking"] });
  try {
    const context = await browser.newContext({locale:"uk-UA", serviceWorkers:"block"});
    const page = await context.newPage();
    page.setDefaultTimeout(10000);
    let work, posts = 0;
    const issues = [];
    page.on("pageerror", () => issues.push("page exception"));
    await context.route("**/*", async route => {
      const req = route.request(), url = new URL(req.url());
      if ((url.origin !== origin && url.origin !== work) || req.url().includes(password)
          || req.url().includes(hash.slice(1)) || url.pathname === "/demo") {
        issues.push("unexpected destination");
        return route.abort();
      }
      if (url.origin === origin && ["/setup","/open"].includes(url.pathname)) {
        if (url.pathname === "/setup") posts++;
        const response = await route.fetch({maxRedirects:0, timeout:90000});
        if (response.ok()) {
          const data = await response.json();
          if (!/^http:\/\/127\.0\.0\.1:\d+\/app$/.test(data.url)
              || new URL(data.url).origin === origin || new URL(data.url).port === "8765") {
            issues.push("work endpoint not isolated");
            return route.abort();
          }
          work = new URL(data.url).origin;
        }
        return route.fulfill({response});
      }
      return route.continue();
    });

    const el = id => page.locator("#" + id);
    async function layout(name, width, height) {
      stage = name;
      await page.setViewportSize({width,height});
      await page.evaluate(() => document.fonts.ready);
      assert(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth));
      if (preview) {
        // Wait for Chromium to composite the resized viewport before the desktop preview.
        await page.evaluate(() => new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve))));
        fs.writeFileSync(path.join(preview, name+".png"),
          await page.screenshot({fullPage:true, animations:"disabled"}), {flag:"wx",mode:0o600});
      }
    }
    async function stay(button, current) {
      if (await el(button).isEnabled()) await el(button).click();
      assert.equal(await el(current).getAttribute("aria-invalid"), "true");
      assert.equal(posts, 0);
    }
    stage = "wizard";
    await page.goto(link);
    await el(restart ? "open" : "start").waitFor();
    assert(!new URL(page.url()).hash);
    assert(!await el("demo").isVisible() || await el("demo").isDisabled());
    if (restart) {
      await layout("reopen", 1280, 800);
      assert(!await el("start").isVisible());
      stage = "duplicate setup";
      const code = await page.evaluate(async ({token, payload}) => {
        const response = await fetch("/setup", {method:"POST",
          headers:{"Content-Type":"application/json","X-ERP-Setup":token},
          body:JSON.stringify(payload)});
        return response.status;
      }, {token:hash.slice(1), payload:{company,owner,password:password+"A",confirmation:password+"A"}});
      assert.equal(code, 409);
      await el("open").click();
    } else {
      await layout("welcome", 1440, 900);
      await layout("mobile", 390, 844);
      await el("start").click();
      await el("name").fill(company.name);
      await el("edrpou").fill("123");
      await stay("company-next", "edrpou");
      await el("edrpou").fill(company.edrpou);
      await el("vat_number").fill("abc");
      await stay("company-next", "vat_number");
      await el("vat_number").fill("");
      await el("salary_payment_day").selectOption("5");
      await layout("company", 390, 844);
      await el("company-next").click();
      await el("first_name").fill(owner.first_name);
      await el("last_name").fill(owner.last_name);
      await el("email").fill("invalid");
      await stay("owner-next", "email");
      await el("email").fill(owner.email);
      await layout("owner", 390, 844);
      await el("owner-next").click();
      await el("password").waitFor();
      await layout("review-mobile", 390, 844);
      await layout("review", 1280, 900);
      assert((await page.locator("body").innerText()).includes(company.name));
      stage = "password validation";
      await el("password").fill("short");
      await el("confirmation").fill("short");
      await stay("create", "password");
      await el("password").fill(password);
      await el("confirmation").fill(password+"X");
      await stay("create", "confirmation");
      await el("password").fill(password);
      await el("confirmation").fill(password);
      await el("show").check();
      assert.equal(await el("confirmation").getAttribute("type"), "text");
      await el("review-back").click();
      assert.equal(await el("email").inputValue(), owner.email);
      await el("owner-next").click();
      assert.equal(await el("password").inputValue(), "");
      assert.equal(await el("confirmation").inputValue(), "");
      assert.equal(await el("password").getAttribute("type"), "password");
      await el("password").fill(password);
      await el("confirmation").fill(password);
      assert(await page.evaluate(() => !(localStorage.length || sessionStorage.length)));
      stage = "create";
      await el("create").click();
    }

    stage = "redirect";
    await page.waitForURL(u => u.origin === work && u.pathname === "/app", {timeout:95000});
    assert.equal(posts, 1);
    stage = "login";
    assert((await el("entry").innerText()).includes("Моє підприємство"));
    assert.equal(await el("password").inputValue(), "");
    await el("email").fill(owner.email);
    await el("password").fill(password);
    await page.locator("#login button").click();
    await page.locator('#content[aria-busy="false"]').waitFor();
    assert.deepEqual(await page.locator("#company option").allTextContents(), [company.name]);
    assert((await el("account").textContent()).includes(owner.first_name));
    assert(!await page.getByText("Повторити", {exact:true}).isVisible());
    stage = "saved details";
    await page.locator('#navigation [data-module="admin"]').click();
    await page.getByText(company.edrpou, {exact:true}).waitFor();
    assert.deepEqual(await page.locator("#content tbody td").allTextContents(),
      [company.name, company.edrpou, "—", "5", "ФІФО", "Загальний № 291"]);
    await page.locator('[data-view="users"]').click();
    await page.getByText(owner.email, {exact:true}).waitFor();
    assert.equal(await page.locator("#content tbody tr").count(), 1);
    assert((await el("content").innerText()).includes("Адміністратор"));
    assert.deepEqual(issues, []);
    await el("exit").click();
    await el("login").waitFor();
  } finally {
    await browser.close();
  }
})().catch(err => {
  // Avoid Playwright traces with selectors, credentials or one-time links.
  console.error(stage, err.name, err.stack.match(/\[eval\]:\d+/)?.[0] || "");
  process.exitCode = 1;
});
"""


@contextmanager
def launcher(directory, env):
    pg_bin = Path(shutil.which("pg_ctl") or "/opt/homebrew/bin/pg_ctl").parent
    args = [sys.executable, "-B", "-m", "scripts.first_run", "--test-dir", str(directory),
            "--pg-bin", str(pg_bin), "--no-browser"]
    with subprocess.Popen(args, cwd=ROOT, env=env, stdin=subprocess.DEVNULL,
                          stdout=subprocess.PIPE, stderr=subprocess.DEVNULL) as child:
        try:
            with selectors.DefaultSelector() as ready:
                ready.register(child.stdout, selectors.EVENT_READ)
                if not ready.select(90):
                    raise TimeoutError("First-run launcher not ready")
            link = child.stdout.readline(1024).decode().strip()
            if not re.fullmatch(r"http://127\.0\.0\.1:\d+/#[-\w]{24,}", link):
                raise AssertionError("Expected a private launcher link")
            yield link
        finally:
            child.terminate()
            try:
                child.wait(45)
            except subprocess.TimeoutExpired:
                child.kill()
                raise


class FirstRunBrowser(unittest.TestCase):
    def setUp(self):
        self.env = {k: os.environ[k] for k in ("PATH", "HOME", "LANG", "TMPDIR") if k in os.environ}
        self.directory = Path(tempfile.mkdtemp(prefix="wiz", dir="/tmp")).resolve()

    def tearDown(self):
        # Never remove an active cluster, even after an interrupted test.
        self.assertFalse(any(self.directory.rglob("postmaster.pid")), "Cluster did not stop")
        shutil.rmtree(self.directory)

    def test_create_and_reopen_isolated_company(self):
        browser_env = dict(self.env)
        for key in ("NODE_PATH", "ERP_TEST_CHROMIUM", "ERP_TEST_FIRST_PREVIEW"):
            if key in os.environ:
                browser_env[key] = os.environ[key]
        password = secrets.token_urlsafe(27)
        for restart in (False, True):
            with launcher(self.directory, self.env) as link:
                payload = json.dumps(dict(link=link, password=password, restart=restart))
                result = subprocess.run(["node", "-e", BROWSER], cwd=ROOT, input=payload,
                                        text=True, capture_output=True, timeout=160, env=browser_env)
                message = result.stderr.replace(password, "[redacted]").replace(link, "[redacted]")
                self.assertEqual(result.returncode, 0, message[-500:])
            self.assertFalse(any(self.directory.rglob("postmaster.pid")), "Cluster did not stop")

    def test_double_submit_one_winner(self):
        password, replacement = secrets.token_urlsafe(27), secrets.token_urlsafe(27)
        owner = dict(first_name="Тест", last_name="Керівник", email="setup.owner@example.com")
        company = dict(name="Перевірка одночасного створення", edrpou="00000002", salary_payment_day=6)
        payload = dict(company=company, owner=owner, password=password, confirmation=password)
        barrier = Barrier(2)
        with launcher(self.directory, self.env) as link:
            origin, key = link.split("/#")
            headers = {"Origin": origin, "X-ERP-Setup": key}
            with httpx.Client(base_url=origin, headers=headers, trust_env=False, timeout=100) as wizard:
                def submit():
                    status = wizard.get("/status")
                    self.assertEqual(status.status_code, 200)
                    self.assertEqual(status.json(), dict(configured=False, demo=False))
                    barrier.wait(timeout=10)
                    return wizard.post("/setup", json=payload)

                with ThreadPoolExecutor(max_workers=2) as workers:
                    results = [workers.submit(submit) for _ in range(2)]
                    responses = [future.result(timeout=115) for future in results]
                self.assertCountEqual([r.status_code for r in responses], [200, 409])
                winner = next(r.json() for r in responses if r.status_code == 200)
                self.assertEqual(wizard.get("/status").json(), dict(configured=True, demo=False))
                self.assertEqual(wizard.post("/demo", json={}).status_code, 404)
                changed = dict(payload, company=dict(company, name="Заміна"),
                               password=replacement, confirmation=replacement)
                self.assertEqual(wizard.post("/setup", json=changed).status_code, 409)
                self.assertRegex(winner["url"], r"^http://127[.]0[.]0[.]1:\d+/app$")
                runtime = winner["url"].removesuffix("/app")
                self.assertNotIn(runtime, (origin, "http://127.0.0.1:8765"))

            with httpx.Client(base_url=runtime + "/api/v1/", trust_env=False, timeout=15) as erp:
                registration = dict(owner, email="new.user@example.com", password=replacement)
                self.assertEqual(erp.post("auth/register", json=registration).status_code, 404)
                login = dict(email=owner["email"], password=replacement)
                self.assertEqual(erp.post("auth/login", json=login).status_code, 401)
                success = erp.post("auth/login", json=dict(login, password=password))
                self.assertEqual(success.status_code, 200)
                erp.headers["Authorization"] = "Bearer " + success.json()["access_token"]
                self.assertEqual(erp.get("auth/me").json()["email"], owner["email"])
                companies = erp.get("companies/").json()
                self.assertEqual([{k: row[k] for k in company} for row in companies], [company])
                base = "companies/" + str(companies[0]["id"]) + "/"
                self.assertEqual(erp.get(base + "desk").json()["roles"], ["admin"])
                self.assertFalse(erp.get("desk/access").json()["can_create_company"])
                for key in ("warehouses", "products", "counterparties"):
                    self.assertEqual(erp.get(base + key).json(), [])

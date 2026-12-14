// Every same-origin request reaches the private test cluster via a Unix socket.
const {chromium} = require("playwright");
const assert = require("node:assert/strict");
const http = require("node:http");
const fs = require("node:fs");
const [socketPath, company, other, unit] = process.argv.slice(2);
const origin = "https://erp.invalid";
assert(fs.statSync(socketPath).isSocket());
assert(Number(company) > 0 && Number(other) > 0 && company !== other);

(async () => {
  const browser = await chromium.launch({
    executablePath:process.env.ERP_TEST_CHROMIUM || undefined,
    headless:true, chromiumSandbox:true, args:["--disable-background-networking"]
  });
  const errors = [], centers = [], previews = [], writes = [];
  try {
    const context = await browser.newContext({viewport:{width:392,height:815}, serviceWorkers:"block"});
    const page = await context.newPage();
    page.setDefaultTimeout(7500);
    page.on("pageerror", e => errors.push(e.message));
    page.on("console", e => { if (e.type() === "error") errors.push(e.text()); });
    await context.route("**/*", async route => {
      const req = route.request(), url = new URL(req.url());
      if (url.origin !== origin || url.search || !url.pathname.startsWith("/api/v1/")) {
        errors.push("Unexpected browser destination");
        return route.abort();
      }
      const data = req.postDataBuffer();
      const opts = {socketPath,path:url.pathname,method:req.method(),headers:{
        host:"erp.invalid",
        ...(data ? {"content-type":"application/json","content-length":data.length} : {}),
        ...(req.headers().authorization ? {authorization:req.headers().authorization} : {})
      }};
      const result = await new Promise((ok,fail) => {
        const r = http.request(opts,res => {
          const chunks = [];
          res.on("data", c => chunks.push(c));
          res.on("end", () => ok({status:res.statusCode,headers:res.headers,body:Buffer.concat(chunks)}));
        });
        r.on("error",fail); r.end(data || undefined);
      });
      if (result.status !== 200) errors.push(url.pathname + " HTTP " + result.status);
      else if (url.pathname.endsWith("/centers")) centers.push(JSON.parse(result.body));
      else if (url.pathname.endsWith("/preview")) previews.push(JSON.parse(result.body));
      else if (url.pathname.endsWith("/reports")) writes.push(JSON.parse(result.body));
      return route.fulfill(result);
    });
    const panel = await page.goto(origin + "/api/v1/management/panel");
    assert.match(panel.headers()["content-security-policy"], /form-action 'none'/);
    assert.equal(panel.headers()["cache-control"],"no-store");
    const el = id => page.locator("#" + id);
    const done = async () => {
      await page.waitForFunction(() => !document.getElementById("workspace").inert);
      assert.deepEqual(errors,[]);
      assert(await page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth));
    };
    const click = async id => {await el(id).click(); await done();};
    await page.locator("[name=email]").fill("management@example.com");
    await page.locator("[name=password]").fill("test-only-management");
    await page.locator("#login button").click();
    await done();
    assert.equal(await page.locator("[name=password]").inputValue(),"");
    await el("company").selectOption(company); await done();
    const openCenters = async () => {
      if (!(await el("centerPanel").evaluate(p => p.open))) await page.locator("#centerPanel summary").click();
    };
    for (const [code,name,kind] of [["S","Магазин","profit"],["A","Офіс <тест>","cost"]]) {
      await openCenters();
      await el("centerCode").fill(code);
      await el("centerName").fill(name);
      await el("centerKind").selectOption(kind);
      if (code === "S") await el("centerDepartment").selectOption(unit);
      await click("saveCenter");
    }
    assert.equal(centers.length,2);
    assert((await el("centerList").textContent()).includes("Офіс <тест>"));
    await el("start").fill("2026-03-01");
    await el("end").fill("2026-03-31");
    await el("includeDepartments").check();
    await click("calculate");
    assert.equal(previews.length,1);
    assert(!previews[0].complete && await el("saveReport").isHidden());
    for (const [code,behavior] of [["702",null],["902","variable"],["92","fixed"]]) {
      await click("addRule");
      const row = page.locator(".rule").last();
      const line = previews[0].lines.find(v => v.account_code === code);
      await row.locator(".source").selectOption(String(line.account_id));
      if (behavior) await row.locator(".behavior").selectOption(behavior);
      if (code === "92") {
        await row.locator(".method").selectOption("weights");
        for (const center of centers) {
          const item = row.locator(".share[data-center='" + center.id + "']");
          await item.locator("input[type=checkbox]").check();
          await item.locator(".weight").fill("1");
        }
      } else {
        await row.locator(".target").selectOption(String(centers[0].id));
      }
    }
    await click("calculate");
    assert(previews.at(-1).complete,await el("notice").textContent());
    assert.equal(previews.at(-1).totals.net_profit,"29.99");
    assert.match(await el("totals").textContent(),/29[,.]99/);
    assert.match(await el("departmentRows").textContent(),/Роздріб/);
    assert.equal(await el("centerRows").locator("tr").count(),2);
    await click("sales");
    assert.match(await el("products").textContent(),/Товар/);
    assert.match(await el("customers").textContent(),/Покупець/);
    await page.setViewportSize({width:1366,height:840});
    await done();
    if (process.env.ERP_TEST_PANEL_PREVIEW) {
      await el("results").screenshot({path:process.env.ERP_TEST_PANEL_PREVIEW});
    }
    await click("saveReport");
    assert.equal(writes.length,1);
    assert.equal(writes[0].report.digest,previews.at(-1).digest);
    await el("history").selectOption(String(writes[0].id));
    await click("openReport");
    assert(await el("saveReport").isHidden());
    await click("reuseReport");
    assert.equal(await page.locator(".rule").count(),3);
    assert.equal(previews.at(-1).digest,writes[0].report.digest);
    await el("company").selectOption(other); await done();
    assert(await el("results").isHidden());
    assert.equal(await page.locator(".rule").count(),0);
    assert(!(await el("workspace").textContent()).includes("Офіс <тест>"));
    await openCenters();
    assert(await el("saveCenter").isHidden());
    assert(await el("includeDepartments").isHidden());
    await click("logout");
    assert(await el("workspace").isHidden());
    assert.equal(await el("company").locator("option").count(),0);
    assert(await page.evaluate(() => !localStorage.length && !sessionStorage.length));
  } finally { await browser.close(); }
})().catch(err => {console.error(err); process.exitCode = 1; });

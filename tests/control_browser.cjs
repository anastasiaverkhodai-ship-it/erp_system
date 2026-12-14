// Every same-origin request reaches the private test cluster via a Unix socket.
const {chromium} = require("playwright");
const assert = require("node:assert/strict");
const http = require("node:http");
const fs = require("node:fs");
const [socketPath, company] = process.argv.slice(2);
const origin = "https://erp.invalid";
assert(fs.statSync(socketPath).isSocket());
assert(Number(company) > 0);

(async () => {
  const browser = await chromium.launch({
    executablePath:process.env.ERP_TEST_CHROMIUM || undefined,
    headless:true, chromiumSandbox:true, args:["--disable-background-networking"]
  });
  const errors = [], writes = [];
  let status, history;
  try {
    const context = await browser.newContext({viewport:{width:392,height:815}, serviceWorkers:"block"});
    const page = await context.newPage();
    page.setDefaultTimeout(7500);
    page.on("pageerror", e => errors.push(e.message));
    page.on("console", e => { if (e.type() === "error") errors.push(e.text()); });
    await context.route("**/*", async route => {
      const req = route.request(), url = new URL(req.url());
      if (url.origin !== origin || (url.search && !/^\?before=\d+$/.test(url.search)) || !url.pathname.startsWith("/api/v1/")) {
        errors.push("Unexpected browser destination");
        return route.abort();
      }
      const data = req.postDataBuffer();
      const opts = {socketPath,path:url.pathname + url.search,method:req.method(),headers:{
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
      if (![200,201].includes(result.status)) errors.push(url.pathname + " HTTP " + result.status);
      else if (url.pathname.endsWith("/status")) status = JSON.parse(result.body);
      else if (url.pathname.endsWith("/actions")) writes.push(req.postDataJSON());
      else if (url.pathname.endsWith("/history")) history = JSON.parse(result.body);
      return route.fulfill(result);
    });
    const panel = await page.goto(origin + "/api/v1/control/panel");
    assert.match(panel.headers()["content-security-policy"], /form-action 'none'/);
    assert.equal(panel.headers()["cache-control"],"no-store");
    const el = id => page.locator("#" + id);
    const done = async () => {
      await page.waitForFunction(() => !document.getElementById("workspace").inert);
      assert.deepEqual(errors,[]);
      assert(await page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth));
      assert(!await el("notice").evaluate(e=>e.classList.contains("error")),await el("notice").textContent());
    };
    const click = async id => {await el(id).click(); await done();};
    const enter = async role => {
      await page.locator("[name=email]").fill("control." + role + "@example.com");
      await page.locator("[name=password]").fill("test-only-control");
      await page.locator("#login button").click();
      await done();
      assert.equal(await page.locator("[name=password]").inputValue(),"");
      if (!await el("company").inputValue()) {await el("company").selectOption(company); await done();}
      assert.equal(status.company_id,Number(company));
      assert(await el("queue").isVisible());
      assert((await el("metrics").textContent()).replace(/\s/g,"").includes("1000,00грн"));
      assert.equal(await el("auditTab").isVisible(),status.can_audit);
    };
    const leave = async () => {
      await click("logout");
      assert(await el("workspace").isHidden());
      for (const id of ["company","caption","requests","facts","events","changes","steps","metrics"])
        assert.equal(await el(id).textContent(),"");
      assert.equal(await el("reason").inputValue(),"");
      assert(await page.evaluate(() => !localStorage.length && !sessionStorage.length));
    };
    const current = () => status.items.find(row => row.kind === "payment" && row.title.includes("PAY-20"));
    const review = async (before,action,after,reason) => {
      const row = current();
      assert.equal(row.state,before);
      assert(row.actions.includes(action));
      await el("kind").selectOption("payment");
      await el("search").fill("немає_збігу_4415");
      assert.equal(await el("requests").locator("tbody tr").count(),0);
      await el("search").fill("PAY-20");
      const lines = el("requests").locator("tbody tr");
      assert.equal(await lines.count(),1);
      await lines.locator("button").click();
      assert(await el("decision").isVisible());
      assert((await el("facts").textContent()).replace(/\s/g,"").includes("1250,00грн"));
      await page.locator('[data-action="' + action + '"]').click();
      assert(await el("decisionForm").isVisible());
      await el("reason").fill("а  ");
      const n = writes.length;
      await el("commit").click();
      assert(await el("decision").isVisible());
      assert.equal(writes.length,n);
      await el("reason").fill(reason);
      await click("commit");
      assert.equal(writes.length,n+1);
      const request = writes.at(-1);
      assert.match(request.request_key,/^[a-f0-9]{32}$/);
      assert.deepEqual(request,{kind:"payment", target_id:row.target_id, action, hash:row.hash,
        reason, request_key:request.request_key});
      assert.equal(current().state,after);
    };
    await enter("author");
    await review("draft","submit","pending","Перевірено реквізити заявки");
    assert(!current().actions.includes("approve"));
    await leave();

    await enter("reviewer");
    await review("pending","approve","exception","Звірено суми та підстави");
    assert(!current().actions.includes("allow"));
    await leave();

    await page.setViewportSize({width:1366,height:900});
    await enter("director");
    if (process.env.ERP_TEST_CONTROL_PREVIEW)
      await el("queue").screenshot({path:process.env.ERP_TEST_CONTROL_PREVIEW});
    await review("exception","allow","approved","Окреме рішення для цього платежу");
    assert.equal(new Set(writes.map(r=>r.request_key)).size,3);
    await page.locator('[data-section="decisions"]').click();
    await el("searchDecision").fill(writes.at(-1).reason);
    assert.equal(await el("events").locator("tbody tr").count(),1);
    await click("auditTab");
    assert(Array.isArray(history.rows) && history.rows.length);
    assert.equal(await el("changes").locator("tbody tr").count(),history.rows.length);
    await el("searchHistory").fill("control_events");
    assert(await el("changes").locator("tbody tr").count() >= 3);
    await el("searchHistory").fill("");
    if (history.next) {
      const first = history.rows[0].id;
      await click("earlier");
      assert(history.rows[0].id < first);
      await click("recent");
      assert.equal(history.rows[0].id,first);
    }
    await page.locator('[data-section="queue"]').click();
    await click("refresh");
    assert.equal(current().state,"approved");
    await leave();
  } finally { await browser.close(); }
})().catch(err => {console.error(err); process.exitCode = 1; });

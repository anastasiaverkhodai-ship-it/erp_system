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
  const errors = [], queries = [], downloads = [];
  let catalog;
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
      if (![200,201].includes(result.status)) errors.push(url.pathname + " HTTP " + result.status);
      else if (url.pathname.endsWith("/catalog")) catalog = JSON.parse(result.body);
      else if (url.pathname.endsWith("/query"))
        queries.push({request:req.postDataJSON(),report:JSON.parse(result.body)});
      else if (url.pathname.includes("/export/"))
        downloads.push({format:url.pathname.split("/").at(-1),request:req.postDataJSON(),bytes:result.body});
      return route.fulfill(result);
    });
    const panel = await page.goto(origin + "/api/v1/reports/panel");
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
    await page.locator("[name=email]").fill("reports.author@example.com");
    await page.locator("[name=password]").fill("test-only-reports");
    await page.locator("#login button").click();
    await done();
    assert.equal(await page.locator("[name=password]").inputValue(),"");
    if (!await el("company").inputValue()) {await el("company").selectOption(company); await done();}
    assert(await el("result").isVisible());
    assert.equal(catalog.company_id,Number(company));
    assert.deepEqual(await page.locator("#report option").evaluateAll(items=>items.map(i=>i.value)),
      ["cash","statement","aging","sales","stock","movements","trial","ledger","vat","management"]);
    const cash = queries.at(-1), lines = page.locator("#scroller tbody tr");
    assert.deepEqual(cash.request,{kind:"cash",start:catalog.start,end:catalog.today});
    assert.equal(cash.report.company_id,Number(company));
    assert.equal(await lines.count(),Math.min(20,cash.report.rows.length));
    assert(await lines.count() >= 7);
    const totals = (await el("metrics").textContent()).replace(/\s/g,"");
    for (const amount of ["185000,00","320000,00","147500,00","357500,00"])
      assert(totals.includes(amount),totals);
    assert.deepEqual(await page.locator("#account_id option").evaluateAll(el=>el.slice(1).map(o=>o.value)),
      catalog.accounts.filter(a=>/^(30|31)/.test(a.code)).map(a=>String(a.id)));
    const first = cash.report.rows[0];
    assert(Object.keys(first.details).length);
    await lines.first().locator("button").click();
    assert(await el("details").isVisible());
    const detail = await el("source").textContent();
    for (const [label,text] of Object.entries(first.details)) {
      assert(detail.includes(label));
      if (text != null) assert(detail.includes(String(text)));
    }
    await click("close");
    await el("search").fill("строка_без_збігів_441299");
    assert.equal(await lines.count(),0);
    await el("search").fill("");
    assert(await el("activity").isVisible());
    await page.locator("#plot g[data-i]").first().press("Enter");
    assert(await el("focusDay").locator("button").isVisible());
    const date = cash.report.rows.map(r=>r.values.date).sort()[0];
    assert.equal(await lines.count(),Math.min(20,cash.report.rows.filter(r=>r.values.date===date).length));
    await el("focusDay").locator("button").click();
    assert.equal(queries.length,1);
    await page.setViewportSize({width:1366,height:900});
    await done();
    if (process.env.ERP_TEST_REPORTS_PREVIEW)
      await el("result").screenshot({path:process.env.ERP_TEST_REPORTS_PREVIEW});
    // A local search must not narrow the server-side export.
    await el("search").fill("строка_без_збігів_441299");
    for (const format of ["xlsx","pdf","csv"]) {
      const [file] = await Promise.all([
        page.waitForEvent("download"),page.locator('[data-export="' + format + '"]').click()
      ]);
      await done();
      assert.equal(await file.failure(),null);
      assert(file.suggestedFilename().endsWith("." + format));
      const chunks = [];
      for await (const chunk of await file.createReadStream()) chunks.push(chunk);
      const bytes = Buffer.concat(chunks), expected = downloads.at(-1);
      assert.equal(expected.format,format);
      assert.deepEqual(expected.request,{...cash.request,hash:cash.report.hash});
      assert(bytes.length && bytes.equals(expected.bytes));
      if (format === "xlsx") assert.equal(bytes.subarray(0,2).toString(),"PK");
      if (format === "pdf") assert.equal(bytes.subarray(0,5).toString(),"%PDF-");
      if (format === "csv") assert(bytes.toString("utf8").includes("\n"));
    }
    assert.equal(downloads.length,3);
    await el("period").selectOption("previous");
    assert(await el("selection").isVisible());
    assert(await el("result").evaluate(e=>e.inert));
    await el("period").selectOption("month");
    await page.locator('[data-kind="ledger"]').click();
    await done();
    assert.equal(queries.at(-1).request.kind,"ledger");
    assert(!await el("search").inputValue());
    assert(await el("activity").isHidden());
    const account = catalog.accounts[0].id;
    await el("account_id").selectOption(String(account));
    assert(await el("result").evaluate(e=>e.inert));
    await click("refresh");
    assert.deepEqual(queries.at(-1).request,{kind:"ledger",start:catalog.today.slice(0,7)+"-01",
      end:catalog.today,account_id:account});
    assert(await el("applied").isVisible());
    await click("clearFilters");
    assert.equal(await el("account_id").inputValue(),"");
    await page.locator('[data-kind="trial"]').click();
    await done();
    const trial = queries.at(-1);
    assert.equal(trial.request.kind,"trial");
    await lines.first().locator("button").click();
    await el("source").locator("button").click();
    await done();
    assert.deepEqual(queries.at(-1).request,{...trial.request,kind:"ledger",
      account_id:Number(trial.report.rows[0].details["ID рахунку"])});
    await click("logout");
    assert(await el("workspace").isHidden());
    for (const id of ["company","report","source","scroller","metrics","plot","optional"])
      assert.equal(await el(id).textContent(),"");
    assert(await page.evaluate(() => !localStorage.length && !sessionStorage.length));
  } finally { await browser.close(); }
})().catch(err => {console.error(err); process.exitCode = 1; });

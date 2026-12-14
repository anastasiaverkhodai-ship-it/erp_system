// Every same-origin request reaches the private test cluster via a Unix socket.
const {chromium} = require("playwright");
const assert = require("node:assert/strict");
const http = require("node:http");
const fs = require("node:fs");
const [socketPath, company, other] = process.argv.slice(2);
const origin = "https://erp.invalid";
assert(fs.statSync(socketPath).isSocket());
assert(Number(company) > 0 && Number(other) > 0 && company !== other);

(async () => {
  const browser = await chromium.launch({
    executablePath:process.env.ERP_TEST_CHROMIUM || undefined,
    headless:true, chromiumSandbox:true, args:["--disable-background-networking"]
  });
  const errors = [], comparisons = [], previews = [], writes = [];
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
      else if (url.pathname.endsWith("/analysis")) comparisons.push(JSON.parse(result.body));
      else if (url.pathname.endsWith("/preview")) previews.push(JSON.parse(result.body));
      else if (req.method() === "POST" && url.pathname.endsWith("/plans")) writes.push(JSON.parse(result.body));
      return route.fulfill(result);
    });
    const panel = await page.goto(origin + "/api/v1/budget/panel");
    assert.match(panel.headers()["content-security-policy"], /form-action 'none'/);
    assert.equal(panel.headers()["cache-control"],"no-store");
    const el = id => page.locator("#" + id);
    const done = async () => {
      await page.waitForFunction(() => !document.getElementById("workspace").inert);
      assert.deepEqual(errors,[]);
      assert(await page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth));
    };
    const click = async id => {await el(id).click(); await done();};
    await page.locator("[name=email]").fill("budget@example.com");
    await page.locator("[name=password]").fill("test-only-budget");
    await page.locator("#login button").click();
    await done();
    assert.equal(await page.locator("[name=password]").inputValue(),"");
    await el("company").selectOption(company); await done();
    assert(await el("planForm").isVisible());
    await el("year").fill("2026");
    await el("opening").fill("50000,00");
    await el("month").selectOption("2");
    await el("m2_capex").fill("0");
    await el("month").selectOption("1");
    await el("m1_sales").fill("210000.001");
    await click("repeat");
    assert.equal(await el("m1_sales").getAttribute("aria-invalid"),"true");
    assert.equal(await el("m2_sales").inputValue(),"");
    const plan = {sales:"210000",purchases:"115000",payroll:"60000",opex:"77000",capex:"20000",
                  cash_in:"225000.0",cash_out:"210000,00"};
    for (const [key, val] of Object.entries(plan)) await el("m1_" + key).fill(val);
    await click("repeat");
    assert.equal(await el("m2_capex").inputValue(),"0");
    assert.equal(await el("m12_sales").inputValue(),"210000,00");
    await click("preview");
    assert.equal(previews.at(-1).totals.closing_cash,"230000.00");
    assert.equal(previews.at(-1).totals.capex,"220000.00");
    await el("m1_sales").fill("210000,00");
    assert(await el("save").isHidden());
    await click("preview");
    await click("save");
    assert.equal(writes.length,1);
    assert(await el("planForm").isHidden());
    assert.equal(await el("through").inputValue(),"");
    await el("through").selectOption("1");
    await click("analyze");
    assert.equal(comparisons.at(-1).totals.sales.variance,"20000.00");
    assert.equal(comparisons.at(-1).totals.sales.forecast,"2540000.00");
    assert.equal(comparisons.at(-1).forecast_closing_cash,"224999.99");
    assert((await el("forecastKpi").textContent()).includes("224 999,99"));
    assert.equal(await el("forecast").locator("tbody tr").count(),8);
    assert.equal(await el("plot").locator("rect").count(),25);
    await el("chartMonths").locator("button").first().click();
    assert((await el("trendValue").textContent()).includes("59 999,99"));
    await el("chartMonths").locator("button").last().click();
    await page.setViewportSize({width:1366,height:840});
    await done();
    if (process.env.ERP_TEST_BUDGET_PREVIEW)
      await el("comparison").screenshot({path:process.env.ERP_TEST_BUDGET_PREVIEW});
    await page.locator("#byMonth summary").click();
    await el("indicator").selectOption("cash_in");
    assert((await el("breakdown").textContent()).includes("222 000,25"));
    assert.equal(await el("breakdown").locator("tbody tr").count(),12);
    await page.locator("#records summary").click();
    assert((await el("sources").textContent()).includes("21.01.2026"));
    await el("through").selectOption("2");
    assert(await el("comparison").isHidden());
    await click("analyze");
    assert.equal(comparisons.at(-1).totals.sales.actual,null);
    assert((await el("warnings").textContent()).length > 0);
    await click("revise");
    assert(await el("scenario").evaluate(e => e.readOnly));
    await el("m1_sales").fill("215000,01");
    await click("preview");
    await el("reason").fill("Враховано нове замовлення");
    await click("save");
    assert.equal(writes.at(-1).revision,2);
    await click("clone");
    assert.equal(await el("m1_sales").inputValue(),"215000,01");
    await el("scenario").fill("Стриманий");
    await el("m1_cash_in").fill("1000");
    await click("preview");
    assert((await el("deficit").textContent()).includes("січень"));
    await click("save");
    assert.equal(writes.at(-1).derived_from_id,writes[1].id);
    await el("history").selectOption(String(writes[0].id));
    await click("openPlan");
    assert(await el("revise").isHidden());
    assert((await el("kpi").textContent()).includes("2 520 000,00"));
    await click("newPlan");
    await el("year").fill("2027");
    await el("opening").fill("9999999999999999,99");
    await click("zeros");
    await click("preview");
    assert((await el("kpi").textContent()).includes("9 999 999 999 999 999,99"));
    page.once("dialog", dialog => dialog.dismiss());
    await el("company").selectOption(other); await done();
    assert.equal(await el("company").inputValue(),company);
    page.once("dialog", dialog => dialog.accept());
    await el("company").selectOption(other); await done();
    assert(await el("newPlan").isHidden());
    assert(await el("plan").isHidden());
    assert(await el("planForm").isHidden());
    assert(!(await el("workspace").textContent()).includes("Стриманий"));
    assert.equal(await el("rows").locator("input").count(),0);
    await click("logout");
    assert(await el("workspace").isHidden());
    assert.equal(await el("company").locator("option").count(),0);
    assert(await page.evaluate(() => !localStorage.length && !sessionStorage.length));
  } finally { await browser.close(); }
})().catch(err => {console.error(err); process.exitCode = 1; });

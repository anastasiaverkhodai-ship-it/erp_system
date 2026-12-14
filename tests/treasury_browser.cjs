// Every same-origin request reaches the private test cluster via a Unix socket.
const {chromium} = require("playwright");
const assert = require("node:assert/strict");
const http = require("node:http");
const fs = require("node:fs");
const [socketPath, company, bank, partner] = process.argv.slice(2);
const origin = "https://erp.invalid";
assert(fs.statSync(socketPath).isSocket());
assert(Number(company) > 0 && Number(bank) > 0 && Number(partner) > 0);

(async () => {
  const browser = await chromium.launch({
    executablePath:process.env.ERP_TEST_CHROMIUM || undefined,
    headless:true, chromiumSandbox:true, args:["--disable-background-networking"]
  });
  const errors = [], positions = [], writes = [];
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
      else if (url.pathname.endsWith("/status") || url.pathname.endsWith("/forecast"))
        positions.push(JSON.parse(result.body));
      else if (req.method() === "POST" && url.pathname.includes("/treasury/"))
        writes.push(JSON.parse(result.body));
      return route.fulfill(result);
    });
    const panel = await page.goto(origin + "/api/v1/treasury/panel");
    assert.match(panel.headers()["content-security-policy"], /form-action 'none'/);
    assert.equal(panel.headers()["cache-control"],"no-store");
    const el = id => page.locator("#" + id);
    const done = async () => {
      await page.waitForFunction(() => !document.getElementById("workspace").inert);
      assert.deepEqual(errors,[]);
      assert(await page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth));
    };
    const click = async id => {await el(id).click(); await done();};
    const tab = async name => {await page.locator('[data-section="' + name + '"]').click(); await done();};
    const login = async actor => {
      await page.locator("[name=email]").fill("treasury." + actor + "@example.com");
      await page.locator("[name=password]").fill("test-only-treasury");
      await page.locator("#login button").click();
      await done();
      assert.equal(await page.locator("[name=password]").inputValue(),"");
      if (!await el("company").inputValue()) {await el("company").selectOption(company); await done();}
      assert(await el("overview").isVisible(), await el("notice").textContent());
      assert.equal(positions.at(-1).company_id,Number(company));
    };
    await login("author");
    assert.equal(positions.at(-1).total.balance,"300000.00");
    const date = offset => {
      const d = new Date(positions.at(-1).as_of + "T00:00:00Z");
      d.setUTCDate(d.getUTCDate() + offset);
      return d.toISOString().slice(0,10);
    };
    const create = async (direction, number, offset, amount, description) => {
      const count = writes.length;
      await click(count ? "create" : "new");
      await el("direction").selectOption(direction);
      await el("number").fill(number);
      await el("resource").selectOption("bank:" + bank);
      await el("counterparty").selectOption(partner);
      await el("purpose").fill(description);
      await el("due").fill(date(offset));
      if (!count) {
        await el("amount").fill("85000,001");
        await click("submit");
        assert((await el("notice").textContent()).includes("копійки"));
        assert.equal(writes.length,0);
      }
      await el("amount").fill(amount);
      await click("submit");
      assert.equal(writes.length,count+1,await el("notice").textContent());
      assert(await el("request").isHidden());
      assert((await el("entries").textContent()).includes(number));
      return writes.at(-1).payment_id;
    };
    const first = await create("outgoing","PL-01",3,"85000,25","Поставка <тест>");
    assert((await el("entries").textContent()).includes("Поставка <тест>"));
    assert.equal(await page.locator('[data-action="approve"]').count(),0);
    await create("incoming","PL-02",8,"160000.50","Очікується оплата замовлення");
    await create("outgoing","PL-03",14,"65000,25","Оренда офісу");
    await create("incoming","PL-04",21,"90000","Платіж за договором");
    await tab("calendar");
    await el("mode").selectOption("active");
    assert.equal(await page.locator("#calendarRows tbody tr").count(),4);
    await page.locator('[data-date="'+date(3)+'"]').click();
    assert((await el("events").textContent()).includes("PL-01"));
    await tab("bank");
    assert(await el("matched").isVisible());
    await click("logout");
    assert(!(await el("workspace").textContent()).includes("PL-01"));
    await login("reviewer");
    await tab("payments");
    const action = code => page.locator('[data-id="' + first + '"][data-action="' + code + '"]');
    await action("reject").click();
    assert(await el("reason").isVisible());
    await click("back");
    assert.equal(writes.length,4);
    await action("approve").click();
    assert(await el("reason").isHidden());
    assert((await el("decisionInfo").textContent()).includes("85 000,25"));
    await click("accept");
    assert.equal(writes.length,5,await el("notice").textContent());
    assert.equal(writes.at(-1).action,"approve");
    assert.equal(await action("approve").count(),0);
    await tab("overview");
    await el("minimum").fill("225000,00");
    await click("forecast");
    const latest = positions.at(-1);
    assert.equal(latest.total.reserved,"85000.25");
    assert.equal(latest.total.available,"214999.75");
    assert.equal(latest.total.closing,"400000.00");
    assert.equal(latest.total.first_gap,date(3));
    assert.equal(latest.total.shortfall,"10000.25");
    assert((await el("metrics").textContent()).includes("214 999,75"));
    assert(await el("warnings").isVisible());
    assert.equal(await el("plot").locator("polyline").count(),1);
    await page.setViewportSize({width:1366,height:900});
    await done();
    if (process.env.ERP_TEST_TREASURY_PREVIEW)
      await el("overview").screenshot({path:process.env.ERP_TEST_TREASURY_PREVIEW});
    await tab("calendar");
    await el("mode").selectOption("risk");
    assert((await el("calendarRows").locator("tbody tr").count()) > 0);
    await tab("payments");
    await el("filter").selectOption("approved");
    assert.equal(await el("entries").locator("tbody tr").count(),1);
    await click("logout");
    assert(await el("workspace").isHidden());
    assert.equal(await el("company").locator("option").count(),0);
    assert(await page.evaluate(() => !localStorage.length && !sessionStorage.length));
  } finally { await browser.close(); }
})().catch(err => {console.error(err); process.exitCode = 1; });

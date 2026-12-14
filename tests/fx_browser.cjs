// Every same-origin request reaches the private test cluster via a Unix socket.
const {chromium} = require("playwright");
const assert = require("node:assert/strict");
const http = require("node:http");
const fs = require("node:fs");
const [socketPath, company, bank, uahBank, partner, revenue] = process.argv.slice(2);
const origin = "https://erp.invalid";
assert(fs.statSync(socketPath).isSocket());
assert(Number(company) > 0 && Number(bank) > 0 && Number(partner) > 0 && Number(uahBank) > 0 && Number(revenue) > 0);

(async () => {
  const browser = await chromium.launch({
    executablePath:process.env.ERP_TEST_CHROMIUM || undefined,
    headless:true, chromiumSandbox:true, args:["--disable-background-networking"]
  });
  const errors = [], positions = [], writes = [], previews = [];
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
      else if (url.pathname.endsWith("/status") || url.pathname.endsWith("/report"))
        positions.push(JSON.parse(result.body));
      else if (url.pathname.endsWith("/preview"))
        previews.push({request:req.postDataJSON(),response:JSON.parse(result.body)});
      else if (url.pathname.endsWith("/post"))
        writes.push({request:req.postDataJSON(),response:JSON.parse(result.body)});
      return route.fulfill(result);
    });
    const panel = await page.goto(origin + "/api/v1/fx/panel");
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
    const first = "2025-01-15", last = "2025-01-31";
    await page.locator("[name=email]").fill("fx.author@example.com");
    await page.locator("[name=password]").fill("test-only-fx");
    await page.locator("#login button").click();
    await done();
    assert.equal(await page.locator("[name=password]").inputValue(),"");
    if (!await el("company").inputValue()) {await el("company").selectOption(company); await done();}
    assert(await el("overview").isVisible(), await el("notice").textContent());
    assert.equal(positions.at(-1).company_id,Number(company));
    const asOf = async date => {
      await el("asOf").fill(date);
      assert(await el("selection").isVisible());
      await click("refresh");
      assert.equal(positions.at(-1).day,date);
    };
    await asOf(last);
    await tab("rates");
    await el("quoteDay").fill(first);
    await el("quantity").fill("125,25");
    await click("convert");
    assert((await el("rateResult").textContent()).includes("5 260,50 UAH"));
    await click("swap");
    assert(await el("rateResult").isHidden());
    const apply = async (date,ref,initial=false) => {
      const prior = writes.length;
      await el("reference").fill(ref);
      await el("opDay").fill(date);
      await click("preview");
      assert(await el("decision").isVisible(),await el("notice").textContent());
      assert((await el("decisionInfo").textContent()).includes(ref));
      assert.equal(writes.length,prior);
      if (initial) {
        const firstKey = previews.at(-1).request.request_key;
        await click("back");
        assert(await el("decision").isHidden());
        assert.equal(writes.length,0);
        await click("preview");
        assert.equal(previews.at(-1).request.request_key,firstKey);
      }
      assert((await el("lines").locator("tbody tr").count())>=2);
      await click("accept");
      assert.equal(writes.length,prior+1,await el("notice").textContent());
      assert.deepEqual(writes.at(-1).request,{...previews.at(-1).request,hash:previews.at(-1).response.hash});
      assert(await el("history").isVisible());
      assert((await el("operations").textContent()).includes(ref));
      return writes.at(-1).response.id;
    };
    await click("new");
    await el("kind").selectOption("buy");
    await el("bank").selectOption(bank);
    await el("uahBank").selectOption(uahBank);
    await el("amount").fill("500,001");
    await el("actual").fill("21250,00");
    await el("reference").fill("Виписка Б-01");
    await click("preview");
    assert.equal(previews.length,0);
    assert((await el("notice").textContent()).includes("двох знаків"));
    await el("amount").fill("500");
    await el("opDay").fill(first);
    await asOf(first);
    assert.equal(await el("amount").inputValue(),"500");
    assert.equal(await el("reference").inputValue(),"Виписка Б-01");
    assert.equal(await el("bank").inputValue(),bank);
    assert.equal(previews.length,0);
    await asOf(last);
    await apply(first,"Виписка Б-01",true);
    await click("new");
    await el("partner").selectOption(partner);
    await el("account").selectOption(revenue);
    await el("amount").fill("2500,00");
    const id = await apply(first,"Акт <b>001</b>");
    assert.equal(await el("operations").locator("b").count(),0);
    await tab("balances");
    await page.locator('[data-debt="' + id + '"]').click();
    assert.equal(await el("debt").inputValue(),String(id));
    assert((await el("instructions").textContent()).includes("Акт <b>001</b>"));
    await el("bank").selectOption(bank);
    await el("amount").fill("1000");
    await apply(last,"Виписка Б-02");
    await tab("overview");
    await click("open");
    await apply(last,"Переоцінка за січень");
    assert(await el("operations").locator("details").count()>0);
    await tab("overview");
    const usd = () => positions.at(-1).totals.find(t=>t.code==="USD");
    assert.equal(usd().receivable,"1500.00");
    assert.equal(usd().bank,"1500.00");
    assert.equal(usd().bank_uah,"64500.00");
    assert.equal(usd().receivable_uah,"64500.00");
    assert.equal(usd().realized,"1000.00");
    assert.equal(usd().unrealized,"2000.00");
    assert.equal(usd().spread,"-250.00");
    assert.equal(await el("comparison").locator("svg").count(),3);
    assert((await el("metrics").textContent()).includes("64 500,00"));
    assert((await el("comparison").textContent()).includes("+2 750,00"));
    await el("yearTitle").click();
    await done();
    assert(await el("yearRows").isVisible());
    await page.setViewportSize({width:1366,height:900});
    await done();
    if (process.env.ERP_TEST_FX_PREVIEW)
      await el("overview").screenshot({path:process.env.ERP_TEST_FX_PREVIEW});
    await asOf(first);
    assert.equal(usd().bank,"500.00");
    assert.equal(usd().receivable,"2500.00");
    await tab("history");
    assert.equal(await el("operations").locator("tbody tr").count(),2);
    await el("eventKind").selectOption("receivable");
    assert.equal(await el("operations").locator("tbody tr").count(),1);
    await click("logout");
    assert(await el("workspace").isHidden());
    assert.equal(await el("company").locator("option").count(),0);
    assert(!(await el("workspace").textContent()).includes("Акт <b>001</b>"));
    assert(await page.evaluate(() => !localStorage.length && !sessionStorage.length));
  } finally { await browser.close(); }
})().catch(err => {console.error(err); process.exitCode = 1; });

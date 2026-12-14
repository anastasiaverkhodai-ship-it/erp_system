// Disposable migrated database. All intercepted same-origin requests go to a private socket.
const {chromium} = require("playwright");
const assert = require("node:assert/strict");
const http = require("node:http");
const fs = require("node:fs");
const [socketPath, company, other, asset, group = "4"] = process.argv.slice(2);
const origin = "https://erp.invalid";
const path = "/api/v1/companies/" + company + "/profit-tax";
assert(fs.statSync(socketPath).isSocket());
assert(Number(company) > 0 && Number(other) > 0 && company !== other);

(async () => {
  const browser = await chromium.launch({
    executablePath:process.env.ERP_TEST_CHROMIUM || undefined,
    headless:true, chromiumSandbox:true, args:["--disable-background-networking"]
  });
  const errors = [], writes = [], views = [];
  let dropReply = true;
  try {
    const context = await browser.newContext({viewport:{width:392,height:815}, serviceWorkers:"block"});
    const page = await context.newPage();
    page.setDefaultTimeout(9000);
    page.on("pageerror", e => errors.push(e.message));
    page.on("console", e => {
      if (e.type() === "error" && !e.text().includes("status of 409")) errors.push(e.text());
    });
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
      if (result.status >= 400 && !(result.status === 409 && url.pathname === path + "/depreciation" && !asset)) {
        console.error(url.pathname, result.status);
        errors.push([url.pathname,result.status]);
      }
      if (result.status < 400 && url.pathname.includes("/profit-tax/")) {
        assert.match(result.headers["cache-control"], /no-store/);
        if (url.pathname === path + "/preview") views.push(JSON.parse(result.body));
        if (url.pathname === path + "/drafts") {
          writes.push({input:req.postDataJSON(), output:JSON.parse(result.body)});
          if (dropReply) {
            dropReply = false; // Commit succeeded. Simulate an unreadable response.
            return route.fulfill({status:200,contentType:"application/json",body:""});
          }
        }
      }
      return route.fulfill(result);
    });
    const panel = await page.goto(origin + "/api/v1/profit-tax/panel");
    assert.match(panel.headers()["content-security-policy"], /form-action 'none'/);
    const el = id => page.locator("#" + id);
    const done = async (needle="") => {
      await page.waitForFunction(() => !document.getElementById("workspace").inert);
      const note = await el("notice").textContent();
      assert(note.includes(needle), JSON.stringify({needle,note}));
      assert(await page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth));
    };
    const click = async (selector,needle) => {
      await page.locator(selector).click();
      await done(needle);
    };
    const selectCompany = async id => { await el("company").selectOption(id); await done(); };
    const login = async () => {
      await page.locator("[name=email]").fill("synthetic@example.com");
      await page.locator("[name=password]").fill("synthetic");
      await click("#login button");
      assert.equal(await page.locator("[name=password]").inputValue(),"");
      await selectCompany(company);
    };
    const difference = async (kind,amount,line) => {
      await click("#addDifference");
      const row = el("differences").locator("fieldset").last();
      await row.locator("select").selectOption(kind);
      await row.locator("[name=amount]").fill(amount);
      await row.locator("[name=source]").fill("Реєстр 2026");
      await row.locator("[name=line]").fill(line);
    };
    const calculate = async () => {
      await el("checked").check();
      await click("#calculate");
      assert(await el("preview").isVisible(), await el("notice").textContent());
      assert.equal(await el("indicators").locator("tr").count(),8);
      assert((await el("lines").locator("tr").count()) >= 2);
    };
    const clean = async () => {
      for (const id of ["profileSource","priorIncome","assetSource","waiverSource","reason","profileReason"])
        assert.equal(await el(id).inputValue(),"");
      for (const id of ["totals","lines","indicators","differences","assetResult","priorDraft","reconciliation"])
        assert.equal(await el(id).textContent(),"");
      assert(await el("preview").isHidden());
      assert(await page.evaluate(() => !localStorage.length && !sessionStorage.length));
    };
    await login();
    await el("priorIncome").fill("1000000,25");
    await el("profileSource").fill("Синтетичний звіт за 2025 рік");
    await el("standard").check();
    await click("#profile button.primary","Параметри збережено");
    assert.equal(await el("period").inputValue(),"2026-12-31");
    assert.equal(await el("period").locator("option").count(),1);
    await el("mode").selectOption("all");
    await click("#assetArea summary");
    await el("assetId").fill(asset || "2147483647");
    await el("assetGroup").selectOption(group);
    await el("assetSource").fill("Картка тестового ОЗ");
    await el("businessUse").check();
    await el("ordinary").check();
    await click("#reviewAsset");
    if (asset) assert((await el("assetResult").textContent()).includes("Чиста різниця"));
    else assert(await page.locator("#notice.error").isVisible());
    assert.equal(await el("differences").locator("fieldset").count(),0);
    await difference("increase","1000","Рядок 1");
    await difference("decrease","300","Рядок 2");
    await calculate();
    assert(await el("reconcile").isHidden());
    assert.equal(views.at(-1).payload.indicators["19"],"54126");
    assert.equal(views.at(-1).payload.official_generation,"BLOCKED");
    await el("differences").locator("[name=amount]").first().fill("1001");
    assert(await el("preview").isHidden() && !(await el("checked").isChecked()));
    await el("differences").locator("[name=amount]").first().fill("1000");
    await calculate();
    await click("#saveDraft","Не вдалося підтвердити");
    await click("#saveDraft","Збережено чернетку");
    assert.equal(writes.length,2);
    assert.deepEqual(writes[0].input,writes[1].input);
    assert.equal(writes[0].output.id,writes[1].output.id);
    assert.equal(writes[1].output.revision,1);
    assert(await el("saveDraft").isHidden());
    await click("#reconcile");
    assert.match(await el("reconciliation").textContent(),/Потрібна перевірка.*54\s126.*Сплату/);
    await click("#refresh");
    await click("#openDraft");
    assert.equal(await el("differences").locator("fieldset").count(),2);
    assert(!(await el("checked").isChecked()));
    await calculate();
    assert(await el("saveDraft").isHidden());
    await el("mode").selectOption("waiver");
    assert(await el("preview").isHidden() && await el("assetArea").isHidden());
    assert.equal(await el("reconciliation").textContent(),"");
    await el("differences").locator("button").first().click();
    await el("differences").locator("button").first().click();
    await el("waiverSource").fill("Тестове рішення 2026");
    await calculate();
    assert.equal(views.at(-1).payload.indicators["19"],"54000");
    assert(await el("reason").isVisible());
    await el("reason").fill("Уточнено рішення");
    await click("#saveDraft","Збережено чернетку");
    assert.equal(writes.length,3);
    assert.equal(writes[2].output.revision,2);
    assert.equal(writes[2].input.replaces_id,writes[0].output.id);
    await selectCompany(other);
    await clean();
    assert(await el("profile").isHidden() && await el("edit").isHidden());
    await click("#logout");
    await clean();
    await page.setViewportSize({width:1280,height:910});
    await login();
    await click("#openDraft");
    await click("#reconcile");
    assert.match(await el("reconciliation").textContent(),/Податок від початку року 54\s000.*Сплату/);
    assert.equal(await el("waiverSource").inputValue(),"Тестове рішення 2026");
    await click("#edit");
    assert(await el("profileReason").isVisible() && await el("preview").isHidden());
    await click("#cancel");
    await click("#logout");
    await clean();
    assert.equal(await el("company").locator("option").count(),0);
    assert.deepEqual(errors,[]);
    console.log("PASS mobile + desktop, company isolation, profile, asset check, differences, preview, lost reply, replay, correction and logout");
  } finally { await browser.close(); }
})().catch(error => {console.error(error);process.exitCode = 1;});

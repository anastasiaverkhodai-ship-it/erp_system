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
  let status;
  const crypto = require("node:crypto");
  const key = crypto.createPrivateKey({key:fs.readFileSync(0),format:"der",type:"pkcs8"});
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
      if (![200,201,202].includes(result.status)) errors.push(url.pathname + " HTTP " + result.status);
      else if (url.pathname.endsWith("/status")) status = JSON.parse(result.body);
      else if (req.method() === "POST" && url.pathname.includes("/exchange/")) writes.push(req.postDataJSON());
      return route.fulfill(result);
    });
    const panel = await page.goto(origin + "/api/v1/exchange/panel");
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
const choose = async (id,option) => {await el(id).selectOption(option); await done();};
    const download = async id => {
      const [file] = await Promise.all([page.waitForEvent("download"),click(id)]);
      return fs.readFileSync(await file.path());
    };
    await page.locator("[name=email]").fill("exchange.author@example.com");
    await page.locator("[name=password]").fill("test-only-exchange");
    await page.locator("#login button").click();
    await done();
    assert.equal(await page.locator("[name=password]").inputValue(),"");
    if (!await el("company").inputValue()) await choose("company",company);
    assert.equal(status.company_id,Number(company));
    assert.equal(status.official,false);
    assert.equal(status.files.length,1);
    assert(status.can_send);
    await click("new");
    await choose("inKind","counterparty");
    assert(await el("inTarget").isHidden());
    const upload = {format:"erp.exchange.v1",kind:"counterparty",
      data:{name:"ТОВ «Тестова поставка»",edrpou:"00042042"}};
    const raw = Buffer.from(JSON.stringify(upload));
    await el("inputFile").setInputFiles({name:"party.json",mimeType:"application/json",buffer:raw});
    await click("importButton");
    assert.equal(writes.length,1);
    assert.deepEqual(Buffer.from(writes[0].content,"base64"),raw);
    const imported = status.files.find(f=>f.flow==="import");
    assert(imported?.target_id > 0);
    assert.equal(imported.kind,"counterparty");
    await click("prepareTab");
    await choose("outKind","counterparty");
    await el("outTarget").fill("0");
    await click("exportButton");
    assert.equal(writes.length,1);
    await el("outTarget").fill(String(imported.target_id));
    await click("exportButton");
    assert.equal(writes.length,2);
    const copy = status.files.find(f=>f.flow==="export" && f.target_id===imported.target_id);
    assert(copy && !copy.verified);
    await choose("flow","export");
    await el("search").fill("нічого не знайдено 000");
    assert.equal(await el("files").locator("tbody tr").count(),0);
    await el("search").fill(copy.sha256);
    const open = async () => {
      await el("search").fill(copy.sha256);
      await choose("flow","export");
      const lines = el("files").locator("tbody tr");
      assert.equal(await lines.count(),1);
      await lines.locator("button").click();
      assert(await el("details").isVisible());
      assert((await el("facts").textContent()).includes(copy.sha256));
    };
    await open();
    const exported = await download("download");
    assert.equal(crypto.createHash("sha256").update(exported).digest("hex"),copy.sha256);
    assert.equal(JSON.parse(exported).data.edrpou,upload.data.edrpou);
    const challenge = await download("challenge");
    assert(challenge.length>0);
    const signature = crypto.sign(null,challenge,key);
    await el("signing").locator("summary").click();
    await choose("key","demo");
    await el("sig").setInputFiles({name:"signed.sig",mimeType:"application/octet-stream",buffer:signature});
    await click("verify");
    assert(status.files.find(f=>f.id===copy.id).verified);
    await page.setViewportSize({width:1366,height:900});
    await open();
    await el("notification").locator("summary").click();
    await choose("channel","webhook");
    await click("send");
    assert(await el("delivery").isVisible());
    assert.equal(writes.length,4);
    assert.equal(new Set(writes.map(r=>r.request_key)).size,writes.length);
    assert(writes.every(w=>/^[a-f0-9]{32}$/.test(w.request_key)));
    assert.deepEqual(writes.at(-1),{file_id:copy.id,channel:"webhook",request_key:writes.at(-1).request_key});
    assert.equal(status.deliveries.length,1);
    const delivery = status.deliveries[0];
    assert.equal(delivery.status,"pending");
    assert.equal(delivery.attempts,0);
    assert(!delivery.can_retry);
    await choose("deliveryState","sent");
    assert.equal(await el("deliveries").locator("tbody tr").count(),0);
    await choose("deliveryState","pending");
    assert.equal(await el("deliveries").locator("tbody tr").count(),1);
    await click("refresh");
    assert(status.files.find(f=>f.id===copy.id).verified);
    assert.equal(status.deliveries[0].status,"pending");
    await click("activityTab");
    await open();
    await el("notification").locator("summary").click();
    assert(await el("send").isHidden());
    assert(await el("noChannels").isVisible());
    assert((await el("facts").textContent()).includes("demo"));
    await el("history").locator("summary").click();
    assert.equal(await el("attempts").locator("li").count(),1);
    const recent = await el("attempts").textContent();
    assert(recent.includes("У черзі") && recent.includes("Вебхук"));
    assert(!recent.includes("example.test") && !recent.includes("test-only-"));
    assert(!recent.includes(signature.toString("base64")));
    await click("close");
    await el("search").fill("");
    await choose("flow","");
    assert.equal(await el("files").locator("tbody tr").count(),3);
    const canonical = value => value && typeof value === "object" ?
      Object.fromEntries(Object.keys(value).sort().map(k=>[k,canonical(value[k])])) : value;
    const receipt = {format:"erp.receipt.v1",key_id:"demo",receipt_id:"receipt-21-test",state:"rejected"};
    const signed = Buffer.from(JSON.stringify(canonical({...receipt,source:JSON.parse(challenge)})));
    receipt.signature = crypto.sign(null,signed,key).toString("base64");
    await click("prepareTab");
    await choose("inKind","receipt");
    await el("inTarget").fill(String(copy.id));
    await el("inputFile").setInputFiles({
      name:"receipt.json",mimeType:"application/json",buffer:Buffer.from(JSON.stringify(receipt))
    });
    await click("importButton");
    assert.equal(writes.length,5);
    assert.equal(status.files.find(f=>f.kind==="receipt").receipt_state,"rejected");
    const result = el("files").locator("tbody tr").filter({hasText:"Внутрішня квитанція"});
    assert((await result.textContent()).includes("Відхилено"));
    await result.locator("button").click();
    assert((await el("facts").textContent()).includes("без статусу ДПС"));
    await click("close");
    assert.equal(await el("files").locator("tbody tr").count(),4);
    if (process.env.ERP_TEST_EXCHANGE_PREVIEW)
      await el("activity").screenshot({path:process.env.ERP_TEST_EXCHANGE_PREVIEW});
    await click("logout");
    assert(await el("workspace").isHidden());
    for (const id of ["company","caption","files","facts","attempts","deliveries","metrics","key","channel"])
      assert.equal(await el(id).textContent(),"");
    for (const id of ["inputFile","sig","search","outTarget"]) assert.equal(await el(id).inputValue(),"");
    assert(await page.evaluate(() => !localStorage.length && !sessionStorage.length));
    assert.deepEqual(errors,[]);
  } finally { await browser.close(); }
})().catch(err => {console.error(err); process.exitCode = 1; });

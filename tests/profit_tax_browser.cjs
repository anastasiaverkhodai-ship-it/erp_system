// Disposable migrated database. All intercepted same-origin requests go to a private socket.
const {chromium} = require("playwright");
const assert = require("node:assert/strict");
const http = require("node:http");
const fs = require("node:fs");
const {createHash} = require("node:crypto");
const [socketPath, company, other, asset, group, quarterCompany] = process.argv.slice(2);
const origin = "https://erp.invalid";
const quarterPath = "/api/v1/companies/" + quarterCompany + "/profit-tax";
let path = "/api/v1/companies/" + company + "/profit-tax";
assert(fs.statSync(socketPath).isSocket());
assert(Number(company) > 0 && Number(other) > 0 && company !== other);
assert(Number(asset) > 0 && group === "4");
assert(Number(quarterCompany) > 0 && ![company,other].includes(quarterCompany));

(async () => {
  const browser = await chromium.launch({
    executablePath:process.env.ERP_TEST_CHROMIUM || undefined,
    headless:true, chromiumSandbox:true, args:["--disable-background-networking"]
  });
  const errors = [], writes = [], views = [], reports = [], reconciliations = [], postings = [];
  const packages = [];
  let dropReply = true, expectedPost;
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
      if (url.pathname.endsWith("/post")) {
        if (url.pathname !== expectedPost || path !== quarterPath || req.method() !== "POST") {
          errors.push("No posting authorized for this request");
          return route.abort();
        }
        expectedPost = null;
      }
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
      const xml = url.pathname.endsWith("/xml");
      if (xml) {
        const body = req.postDataJSON();
        packages.push({status:result.status,headers:result.headers,reportDigest:body.report_digest,
          confirmed:body.confirmed, prior:body.accepted_draft_id, relief:body.relief_confirmed});
      }
      if (result.status >= 400 && !(result.status === 409 && (
        (url.pathname === path + "/depreciation" && req.postDataJSON().asset_id === 2147483647) ||
        (xml && path !== quarterPath)))) {
        console.error(url.pathname, result.status);
        errors.push([url.pathname,result.status]);
      }
      if (result.status < 400 && url.pathname.includes("/profit-tax/")) {
        assert.match(result.headers["cache-control"], /no-store/);
        if (url.pathname === path + "/preview") views.push(JSON.parse(result.body));
        if (url.pathname.endsWith("/report")) reports.push(JSON.parse(result.body));
        if (url.pathname.endsWith("/reconciliation")) reconciliations.push(JSON.parse(result.body));
        if (url.pathname.endsWith("/post")) postings.push({input:req.postDataJSON(), output:JSON.parse(result.body)});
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
    const login = async (choice = company) => {
      await page.locator("[name=email]").fill("synthetic@example.com");
      await page.locator("[name=password]").fill("synthetic");
      await click("#login button");
      assert.equal(await page.locator("[name=password]").inputValue(),"");
      await selectCompany(choice);
    };
    const difference = async (kind,amount,line) => {
      await click("#addDifference");
      const row = el("differences").locator("fieldset").last();
      await row.locator("[name=kind]").selectOption(kind);
      await row.locator("[name=amount]").fill(amount);
      await row.locator("[name=source]").fill("Реєстр 2026");
      await row.locator("[name=line]").fill(line);
      return row;
    };
    const calculate = async (minimumLines = 2) => {
      await el("checked").check();
      await click("#calculate");
      assert(await el("preview").isVisible(), await el("notice").textContent());
      assert.equal(await el("indicators").locator("tr").count(),8);
      assert((await el("lines").locator("tr").count()) >= minimumLines);
    };
    const report = async revision => {
      await click("#report");
      assert(await el("reportArea").isVisible(),await el("notice").textContent());
      const request = page.waitForEvent("download");
      await el("downloadReport").click();
      const download = await request;
      assert.equal(download.suggestedFilename(),"profit-internal-" + company + "-2026-12-31-v" + revision + ".json");
      const bytes = [];
      for await (const chunk of await download.createReadStream()) bytes.push(chunk);
      const data = JSON.parse(Buffer.concat(bytes));
      await download.delete();
      assert.deepEqual(data,reports.at(-1));
      assert.equal(data.revision,revision);
      assert.equal(data.official_generation,"BLOCKED");
      assert.equal(data.kind,"internal");
      assert.equal(data.digest,writes.at(-1).output.digest);
      assert.match(data.report_digest,/^[0-9a-f]{64}$/);
      assert.equal(await el("reportRows").locator("tr").count(),data.changes.length);
      return data;
    };
    const reconcile = async () => {
      await click("#reconcile");
      assert.equal(reconciliations.at(-1).can_post,false);
      assert(await el("posting").isHidden() && await el("postDraft").isHidden());
    };
    const xmlCleared = async () => {
      assert(await el("xmlArea").isHidden());
      assert.equal(await el("downloadXml").getAttribute("href"),null);
      assert.equal(await el("downloadXml").getAttribute("download"),null);
      assert.equal(await el("xmlResult").textContent(),"");
      assert(await el("xmlForm").evaluate(form => Array.from(form.elements).every(field =>
        !field.name || ["number","sequence"].includes(field.name) ||
        (field.type === "checkbox" ? !field.checked : !field.value))));
      assert.equal(await el("xmlPrior").locator("option").count(),0);
    };
    const xmlExport = async (annual,prior) => {
      const latest = reports.at(-1);
      await click("#xmlArea summary");
      const field = name => el("xmlForm").locator('[name="' + name + '"]');
      await el("xmlStatus").selectOption(prior ? "correction" : "regular");
      for (const [key,item] of Object.entries({
        edrpou:annual ? "87654321" : "12345678", kved:"62.01", address:"Тестова адреса 123",
        zip_code:"01001", authority_code:"2650", authority_name:"Тестовий орган ДПС",
        director:"Тестовий Керівник", director_tax_id:"1111111111",
        accountant:"Тестова Бухгалтерка", accountant_tax_id:"2222222222",
        filled_on:annual ? "2027-01-15" : prior ? "2026-10-12" : "2026-04-15",
        financials_reference:"Синтетичний комплект №1"
      })) await field(key).fill(item);
      await field("financials").selectOption(annual ? "full" : "interim");
      if (prior) {
        await el("xmlPrior").selectOption(String(prior.draft_id));
        await el("xmlSequence").fill("1");
        await el("xmlReceipt").fill("Тестова квитанція 2 від 15.04.2026");
        assert(await el("xmlRelief").isVisible() && !(await el("xmlRelief").isChecked()));
      } else {
        assert(await el("xmlPrior").isHidden() && await el("xmlRelief").isHidden());
        assert.equal(await el("xmlSequence").inputValue(),"0");
      }
      const before = packages.length;
      assert(!(await el("xmlConfirmed").isChecked()));
      await click("#buildXml");
      assert.equal(packages.length,before);
      await el("xmlConfirmed").check();
      await click("#buildXml");
      assert.equal(packages.length,before+1);
      const response = packages.at(-1);
      assert.equal(response.reportDigest,latest.report_digest);
      assert.equal(response.prior,prior?.draft_id ?? null);
      assert(response.confirmed && !response.relief);
      if (annual) {
        assert.equal(response.status,409);
        assert(await page.locator("#notice.error").isVisible());
        await xmlCleared();
        return;
      }
      const version = prior ? "30" : "29";
      const name = "profit-tax-2026-03-" + latest.draft_id + ".zip";
      assert.equal(response.status,200);
      assert.equal(response.headers["x-erp-xml-validation"],"PASS");
      assert.equal(response.headers["x-erp-filing-status"],"BLOCKED");
      assert.equal(response.headers["x-erp-schema-version"],version);
      assert(response.headers["content-disposition"].includes(name));
      assert(await el("downloadXml").isVisible(),await el("notice").textContent());
      const request = page.waitForEvent("download");
      await el("downloadXml").click();
      const download = await request;
      assert.equal(download.suggestedFilename(),name);
      const parts = [];
      for await (const chunk of await download.createReadStream()) parts.push(chunk);
      await download.delete();
      const bytes = Buffer.concat(parts);
      assert.equal(bytes.readUInt32LE(0),0x04034b50);
      assert.equal(createHash("sha256").update(bytes).digest("hex"),response.headers["x-erp-package-sha256"]);
      const suffix = version + (prior ? "301" : "100") + "000000120320262650.xml";
      assert(bytes.includes("26500012345678J01001" + suffix));
      if (prior) assert(bytes.includes("26500012345678J01118" + suffix));
      // Editing even a single operator detail revokes the previously generated archive.
      await field("address").fill("Інша тестова адреса 1");
      assert.equal(await el("downloadXml").getAttribute("href"),null);
      assert(!(await el("xmlConfirmed").isChecked()));
    };
    const clean = async () => {
      await xmlCleared();
      for (const id of ["profileSource","priorIncome","assetSource","waiverSource","reason","profileReason","postingSource"])
        assert.equal(await el(id).inputValue(),"");
      for (const id of ["totals","lines","indicators","differences","assetResult","priorDraft","reconciliation",
                        "assetList","amRows","amTransfer","riRows","riTransfer","reportRows","reportSummary",
                        "postingNote","postingPlan"])
        assert.equal(await el(id).textContent(),"");
      assert.equal(await el("downloadReport").getAttribute("href"),null);
      assert.equal(await el("downloadReport").getAttribute("download"),null);
      assert(await el("reportArea").isHidden() && await el("postDraft").isHidden());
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
    const addAsset = async id => {
      await el("assetId").fill(id);
      await el("assetGroup").selectOption(group);
      await el("assetSource").fill("Картка тестового ОЗ");
      await el("businessUse").check();
      await el("ordinary").check();
      await click("#reviewAsset");
    };
    await addAsset("2147483647");
    assert(await page.locator("#notice.error").isVisible());
    assert.equal(await el("assetList").textContent(),"");
    await addAsset(asset);
    assert.match(await el("assetResult").textContent(),/Чиста різниця/);
    await addAsset(asset);
    assert.match(await el("notice").textContent(),/вже додано/);
    assert.equal(await el("assetList").locator("button").count(),1);
    await click("#clearAsset");
    await click("#assetList button");
    assert.equal(await el("assetList").textContent(),"");
    await addAsset(asset);
    assert.equal(await el("differences").locator("fieldset").count(),0);
    const grant = await difference("140.5.16","500","Грант");
    await grant.locator("[name=grant_limit]").fill("1000");
    const involved = await difference("140.6.3","220","Залучений ОЗ");
    await involved.locator("[name=asset_id]").selectOption(asset);
    await calculate();
    assert.equal(views.at(-1).payload.input.adjustments[0].grant_limit,1000);
    assert.equal(views.at(-1).payload.input.adjustments[1].asset_id,Number(asset));
    assert.equal(views.at(-1).payload.indicators["03"],"15387");
    await involved.locator("button").click();
    await grant.locator("button").click();
    await difference("provision_create","1000","Рядок 1");
    await difference("provision_use","300","Рядок 2");
    await calculate();
    assert(await el("reconcile").isHidden());
    assert(await el("report").isHidden());
    const computed = views.at(-1).payload;
    assert.equal(computed.indicators["19"],"50166");
    assert.equal(computed.indicators["03"],"15367");
    assert.equal(computed.ri.increase,"37667");
    assert.equal(computed.ri.decrease,"22300");
    assert.equal(computed.ri.net,computed.indicators["03"]);
    assert.equal(computed.ri.complete,true);
    assert.equal(computed.am.a17.tax,"22000");
    assert.equal(computed.am.book_total,"36667");
    assert.match(await el("amRows").textContent(),/A4.*A17.*22\s000/);
    assert.match(await el("riRows").textContent(),/1\.1\.1.*1\.2\.1.*2\.1\.1.*2\.2\.1/);
    assert.match(await el("riTransfer").textContent(),/15\s367.*03/);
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
    assert.deepEqual(writes[1].input.calculation.assets,[{asset_id:Number(asset), tax_group:4,
      source:"Картка тестового ОЗ", business_use:true, no_special_rules:true}]);
    assert.equal(writes[1].input.calculation.adjustments.length,2);
    assert(await el("saveDraft").isHidden());
    const initial = await report(1);
    assert.equal(initial.previous,null);
    assert.equal(initial.changes.length,0);
    assert.equal(initial.indicators["19"],"50166");
    assert.equal(initial.am.a17.tax,"22000");
    await reconcile();
    assert.match(await el("reconciliation").textContent(),/Потрібна перевірка.*50\s166.*Сплату/);
    await selectCompany(other);
    await clean();
    await selectCompany(company);
    await click("#refresh");
    await click("#openDraft");
    assert.equal(await el("differences").locator("fieldset").count(),2);
    assert.match(await el("assetList").textContent(),/Картка тестового ОЗ/);
    assert.match(await el("amRows").textContent(),/A17.*22\s000/);
    assert(!(await el("checked").isChecked()));
    await calculate();
    assert(await el("saveDraft").isHidden());
    await el("mode").selectOption("waiver");
    assert(await el("preview").isHidden() && await el("assetArea").isHidden());
    assert.equal(await el("assetList").textContent(),"");
    assert.equal(await el("amRows").textContent(),"");
    for (const kind of ["provision_create","provision_use","provision_reduce","140.6.3"]) {
      assert.deepEqual(await page.locator('#differences option[value="' + kind + '"]')
        .evaluateAll(items => items.map(option => option.disabled)), [true,true], kind);
    }
    assert.equal(await el("reconciliation").textContent(),"");
    await el("differences").locator("button").first().click();
    await el("differences").locator("button").first().click();
    await el("waiverSource").fill("Тестове рішення 2026");
    await calculate();
    assert.equal(views.at(-1).payload.indicators["19"],"47400");
    assert.equal(views.at(-1).payload.am,null);
    assert.deepEqual(views.at(-1).payload.input.assets,[]);
    assert(await el("am").isHidden());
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
    const updated = await report(2);
    assert.equal(updated.previous.draft_id,initial.draft_id);
    assert.equal(updated.previous.digest,initial.digest);
    assert.equal(updated.am,null);
    assert.equal(updated.indicators["19"],"47400");
    const taxChange = updated.changes.find(row => row.section === "main" && row.code === "19");
    assert.deepEqual([taxChange.previous,taxChange.current,taxChange.delta],["50166","47400","-2766"]);
    assert(updated.changes.some(row => row.section === "AM" && row.code === "A17" &&
      row.field === "tax" && row.previous === "22000" && row.current === null));
    assert(updated.changes.some(row => row.section === "RI" && row.code === "03" && row.delta === "-15367"));
    assert.match(await el("reportRows").textContent(),/Основна частина.*19.*-2\s766/);
    await reconcile();
    assert.match(await el("reconciliation").textContent(),/Податок від початку року 47\s400.*Сплату/);
    assert.equal(await el("waiverSource").inputValue(),"Тестове рішення 2026");
    await xmlExport(true);
    await click("#edit");
    assert(await el("profileReason").isVisible() && await el("preview").isHidden());
    assert.equal(await el("downloadReport").getAttribute("href"),null);
    await click("#cancel");
    await el("mode").selectOption("all");
    await click("#assetArea summary");
    await addAsset(asset);
    await click("#logout");
    await clean();
    assert.equal(await el("company").locator("option").count(),0);
    assert.equal(postings.length,0);

    // Separate company with an open, already elapsed quarter and explicit posting rights.
    path = quarterPath;
    await login(quarterCompany);
    await el("priorIncome").fill("50000000");
    await el("profileSource").fill("Тестовий річний звіт за 2025 рік");
    await el("standard").check();
    await click("#profile button.primary","Параметри збережено");
    assert.equal(await el("period").inputValue(),"2026-03-31");
    assert.equal(await el("period").locator("option").count(),4);
    await el("mode").selectOption("all");
    const post = async (tax, previous) => {
      await calculate(1);
      assert.equal(views.at(-1).payload.indicators["19"],tax);
      if (previous) await el("reason").fill("Враховано збитки попереднього року");
      await click("#saveDraft","Збережено чернетку");
      const current = writes.at(-1).output;
      assert(await el("postDraft").isHidden());
      await xmlCleared();
      await click("#report");
      await xmlExport(false,previous);
      await click("#reconcile");
      const before = reconciliations.at(-1);
      assert.equal(before.can_post,true, before.posting_note);
      assert.equal(before.prior_posting_id,previous?.id ?? null);
      assert.equal(before.amount,tax);
      assert.equal(before.recorded,previous ? "18000.00" : "0.00");
      assert.equal(before.difference,previous ? "-180.00" : "18000.00");
      assert(await el("postDraft").isVisible() && !(await el("confirmed").isChecked()));
      if (previous) assert.match(await el("postingPlan").textContent(),/Сторнувати.*17\s820/);
      const source = "Синтетична довідка №" + current.revision + " від 31.03.2026";
      await el("postingSource").fill(source);
      const count = postings.length;
      await click("#postDraft");
      assert.equal(postings.length,count); // Explicit checkbox is required.
      await el("confirmed").check();
      const dialog = async accept => {
        let question;
        page.once("dialog", async event => {
          question = event.message();
          if (accept && event.type() === "confirm" && question.includes(source)) {
            expectedPost = quarterPath + "/drafts/" + current.id + "/post";
            await event.accept();
          } else await event.dismiss();
        });
        await click("#postDraft",accept ? "Операцію збережено" : "");
        assert(question?.includes(source));
        if (previous) assert.match(question,/Сторнувати/);
      };
      await dialog(false);
      assert.equal(postings.length,count);
      await dialog(true);
      assert.equal(postings.length,count + 1);
      const {input,output} = postings.at(-1);
      assert.equal(input.confirmed,true);
      assert.equal(input.prior_posting_id,previous?.id ?? null);
      assert.equal(input.source,source);
      assert.equal(input.expected_digest,current.digest);
      assert.equal(output.draft_id,current.id);
      assert.equal(output.amount,tax);
      assert(output.journal_id > 0);
      if (previous) assert(output.reversal_id > 0);
      else assert.equal(output.reversal_id,null);
      assert(await el("postDraft").isHidden());
      await reconcile();
      const after = reconciliations.at(-1);
      assert.equal(after.status,"matched");
      assert.equal(after.recorded,tax + ".00");
      assert.equal(after.difference,"0.00");
      assert.deepEqual(after.journal_ids,previous ?
        [previous.journal_id,output.reversal_id,output.journal_id] : [output.journal_id]);
      return output;
    };
    const posted = await post("18000");
    await difference("loss","1000","Збитки 2025");
    await xmlCleared();
    await post("17820",posted);
    assert.equal(postings.length,2);
    assert.equal(packages.length,3);
    await selectCompany(other);
    await clean();
    await click("#logout");
    await clean();
    assert.deepEqual(errors,[]);
    console.log("PASS mobile + desktop, company isolation, assets, AM, RI, grants, replay, correction, download, explicit accrual, reversal and logout");
  } finally { await browser.close(); }
})().catch(error => {console.error(error);process.exitCode = 1;});

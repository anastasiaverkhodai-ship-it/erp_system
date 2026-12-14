// Private browser harness. Production endpoints are neither loaded nor contacted.
const {chromium}=require("playwright");
const fs=require("node:fs");
const http=require("node:http");
const assert=require("node:assert/strict");
const [socketPath,company,other,incoming,outgoing]=process.argv.slice(2);
const origin="https://erp.invalid";
assert(fs.statSync(socketPath).isSocket());
const preview=process.env.ERP_TEST_DESK_PREVIEW;

(async()=>{
  const browser=await chromium.launch({executablePath:process.env.ERP_TEST_CHROMIUM || undefined,
    headless:true,chromiumSandbox:true,args:["--disable-background-networking"]});
  const context=await browser.newContext({viewport:{width:1440,height:1180},locale:"uk-UA",serviceWorkers:"block"});
  const page=await context.newPage();
  const errors=[],writes=[];
  let failList=false,uncertain=false,expire=false,slow=false,stage="start";
  page.setDefaultTimeout(6500);
  page.on("pageerror",e=>errors.push(e.message));
  page.on("console",e=>{if(e.type()==="error" && !e.text().includes("Failed to load resource")) errors.push(e.text());});
  await context.route("**/*",async route=>{
    const req=route.request(), url=new URL(req.url());
    if(url.origin!==origin || !/^\/(app(\/assets\/desk[\w.]+)?|api\/v1\/.*)$/.test(url.pathname)
       || url.searchParams.has("access_token")) {
      errors.push("Unexpected destination");return route.abort();
    }
    if(uncertain && req.method()==="POST" && url.pathname.endsWith("/counterparties")) {
      uncertain=false;return route.fulfill({status:502,json:{detail:"synthetic server exception"}});
    }
    if(failList && url.pathname.endsWith("/counterparties")) {
      failList=false;return route.fulfill({status:503,json:{detail:"synthetic server exception"}});
    }
    if(expire && url.pathname.endsWith("/auth/me")) return route.fulfill({status:401,json:{}});
    const body=req.postDataBuffer();
    const opts={socketPath,path:url.pathname+url.search,method:req.method(),headers:{
      host:"erp.invalid",...(body?{"content-type":"application/json","content-length":body.length}:{}),
      ...(req.headers().authorization?{authorization:req.headers().authorization}:{})
    }};
    const result=await new Promise((ok,fail)=>{
      const r=http.request(opts,res=>{
        const chunks=[];
        res.on("data",c=>chunks.push(c));
        res.on("end",()=>ok({status:res.statusCode,headers:res.headers,body:Buffer.concat(chunks)}));
      });
      r.on("error",fail);r.end(body||undefined);
    });
    if(![200,201,202,204].includes(result.status)) errors.push(req.method()+" "+url.pathname+" "+result.status+" "+result.body.toString().slice(0,230));
    if(req.method()!=="GET") writes.push(url.pathname);
    if(slow && url.pathname.endsWith("/counterparties")) {
      slow=false;
      await new Promise(resolve=>setTimeout(resolve,350));
    }
    await route.fulfill(result);
  });
  const el=id=>page.locator("#"+id);
  const check=async()=>{
    assert.deepEqual(errors,[]);
    assert(await page.evaluate(()=>document.documentElement.scrollWidth<=window.innerWidth));
  };
  const done=async()=>{
    await page.waitForFunction(()=>document.querySelector("#content").getAttribute("aria-busy")==="false"
      && !document.querySelector(".loading") && !document.querySelector("dialog").open);
    await check();
    assert.equal(await page.getByText("Повторити",{exact:true}).count(),0);
  };
  const go=async(key,tab)=>{
    stage=key+"/"+tab;
    if(await el("menu").isVisible()) await el("menu").click();
    await page.locator('[data-module="'+key+'"]:visible').click();
    if(tab) await page.locator('[data-view="'+tab+'"]').click();
    await done();
  };
  const save=async()=>{
    await el("dialog").locator('button[type="submit"]').click();
    await done();
  };
  const field=name=>el("dialog").locator('[name="'+name+'"]');
  try {
    const result=await page.goto(origin+"/app");
    assert.equal(result.headers()["cache-control"],"no-store");
    assert.match(result.headers()["content-security-policy"],/frame-ancestors 'none'/);
    assert.equal(await page.locator("html").getAttribute("lang"),"uk");
    await el("email").fill("desk@example.com");
    await el("password").fill("only-for-private-test");
    await el("password").press("Enter");
    await el("company").selectOption(company);
    await done();
    stage="dashboard";
    const month=el("overview-month");
    await el("overview-year").fill("2026");
    await month.selectOption("11");
    const numbers=(await page.locator(".tile strong").allTextContents()).map(s=>s.replace(/[^\d,−]/g,"").replace(",",".").replace("−","-"));
    assert.deepEqual(numbers,[incoming,outgoing,(Number(incoming)-Number(outgoing)).toFixed(2)]);
    assert.equal(await page.locator(".plot rect").count(),12);
    assert.equal(await page.locator(".recent tbody tr").count(),6);
    await month.evaluate(e=>e.blur());
    assert.equal(await month.locator("option:checked").textContent(),"Листопад");
    if(preview) await page.screenshot({path:preview,fullPage:true});
    await page.keyboard.press("Control+k");
    await el("dialog").locator('input[type="search"]').fill("Контрагенти");
    await page.keyboard.press("Enter");
    await done();
    assert.equal(await el("content").locator("tbody tr").count(),4);
    stage="create partner";
    await el("new").click();
    await field("name").fill("Клен Тест");
    await field("edrpou").fill("11223344");
    await save();
    const search=el("content").locator("input[type=search]");
    await search.fill("КЛЕН");
    assert.equal(await el("content").locator("tbody tr").count(),1);
    await el("content").locator("th button").first().click();
    assert.equal(await page.locator('th[aria-sort="ascending"]').count(),1);
    await search.fill("неіснуючий");
    await page.getByText("Очистити фільтри").click();
    assert.equal(await el("content").locator("tbody tr").count(),5);
    await require("./desk_orders.cjs")(page,go,done);
    for(const [key,tab] of [["cash","payments"],["bank","payments"],["ledger","journal"],["vat","invoices"],
       ["payroll","periods"],["budget","plans"],["reports","catalog"],["assets","groups"]]) await go(key,tab);
    await el("new").click();
    await field("name").fill("Меблі");await field("code").fill("DESK-22");
    await save();
    await el("content").getByText("Меблі").first().waitFor();
    await go("admin","users");
    await el("content").getByText("desk@example.com").waitFor();
    await go("admin","company");
    await el("new").click();
    await field("name").fill("ТОВ «Липа Плюс»");
    page.once("dialog",d=>d.accept());
    await save();
    await page.waitForFunction(()=>document.querySelector("#company")?.selectedOptions[0]?.textContent.includes("Плюс"));
    await done();
    stage="retry";
    failList=true;
    await page.locator('[data-module="catalog"]:visible').click();
    await page.getByText("Повторити",{exact:true}).click();
    await done();
    stage="uncertain write";
    uncertain=true;
    await el("new").click();
    await field("name").fill("Тест невідомого результату");
    await el("dialog").locator('button[type="submit"]').click();
    await page.getByText(/Не вдалося підтвердити запис/).waitFor();
    assert(await el("dialog").locator('button[type="submit"]').isDisabled());
    await page.keyboard.press("Escape");
    stage="mobile";
    await page.setViewportSize({width:390,height:844});
    await go("home");
    await page.locator("summary").click();
    assert.equal(await page.locator(".breakdown tbody tr").count(),6);
    await check();
    await page.locator("summary").click();
    if(preview) await page.screenshot({path:preview.replace(".png","-mobile.png"),fullPage:true});
    await go("catalog","counterparties");
    await el("new").click();
    await field("name").waitFor();
    await check();
    assert(await field("name").evaluate(e=>e===document.activeElement));
    await page.keyboard.press("Escape");
    assert(await el("new").evaluate(e=>e===document.activeElement));
    await page.setViewportSize({width:320,height:710});
    await check();
    await go("home");
    assert(await page.locator(".recent .scroll").evaluate(e=>e.scrollWidth<=e.clientWidth));
    await go("catalog","counterparties");
    stage="role switch";
    slow=true;
    await el("menu").click();
    await page.locator('#dialog [data-module="catalog"]').click();
    await page.locator(".loading").waitFor();
    await el("company").selectOption(other);
    await done();
    assert.equal(await el("navigation").locator('[data-module="bank"]').count(),0);
    await go("catalog","counterparties");
    await el("content").getByText("Поки немає записів").waitFor();
    assert.equal(await el("new").count(),0);
    assert.equal(await page.getByText("Клен Тест").count(),0);
    assert(!writes.some(s=>s.includes("/companies/"+other+"/")));
    expire=true;
    await el("refresh").click();
    await el("login-error").getByText(/Сеанс завершено/).waitFor();
    assert.equal(await el("password").inputValue(),"");
    assert.equal(await el("content").textContent(),"");
    assert(await page.evaluate(()=>!localStorage.length && !sessionStorage.length));
    await check();
  } catch(e) {
    console.error("Stage:",stage,errors,await page.locator(".error,.message,#login-error").allTextContents());
    if(preview) await page.screenshot({path:preview.replace(".png","-failed.png")});
    throw e;
  } finally {await browser.close();}
})().catch(err=>{console.error(err);process.exitCode=1;});

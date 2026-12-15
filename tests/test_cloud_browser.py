"""Two browser sessions on an isolated cloud worker. All HTTP traffic stays on loopback."""
import json
import os
import secrets
import subprocess

from tests.test_cloud_server import hosted


BROWSER = r"""
const assert=require("node:assert/strict");
const {createHmac}=require("node:crypto");
const http=require("node:http");
const {chromium}=require("playwright");
const {worker,setup,admin,employee}=JSON.parse(require("node:fs").readFileSync(0,"utf8"));
const origin="https://test.up.railway.app";
const address=origin+"/app";
const local=new URL(worker);
assert.equal(local.hostname,"127.0.0.1");
assert.equal(local.protocol,"http:");
let step="startup";

// The browser sees the intended origin. No DNS, HTTPS service or external account is used.
function forward(request) {
  return new Promise((resolve,reject)=>{
    const target=new URL(request.url());
    assert.equal(target.origin,origin);
    const headers={host:target.host,"x-forwarded-proto":"https","x-real-ip":"203.0.113.1"};
    const original=request.headers();
    for(const name of ["authorization","content-type","origin","accept"]) {
      if(original[name]) headers[name]=original[name];
    }
    const body=request.postDataBuffer();
    if(body) headers["content-length"]=String(body.length);
    if(request.method()==="POST") assert.equal(headers.origin,origin);
    const req=http.request({
      hostname:"127.0.0.1",port:local.port,path:target.pathname+target.search,
      method:request.method(),headers,agent:false
    },response=>{
      const chunks=[];
      response.on("data",chunk=>chunks.push(chunk));
      response.on("error",reject);
      response.on("end",()=>{
        const headers={...response.headers};
        for(const name of ["connection","transfer-encoding","content-length"]) delete headers[name];
        resolve({status:response.statusCode,headers,body:Buffer.concat(chunks)});
      });
    });
    req.on("error",reject);
    req.end(body);
  });
}

// Independent software authenticator. Wait for the next real window after enrollment.
async function otp(secret,previous=-1) {
  const alphabet="ABCDEFGHIJKLMNOPQRSTUVWXYZ234567";
  assert(/^[A-Z2-7]{32}$/.test(secret));
  const bits=Array.from(secret,c=>alphabet.indexOf(c).toString(2).padStart(5,"0")).join("");
  const key=Buffer.from(bits.match(/.{8}/g).map(b=>parseInt(b,2)));
  for(;;) {
    const now=Date.now(), counter=Math.floor(now/30000);
    if(counter>previous && now%30000<25500) {
      const buf=Buffer.alloc(8);
      buf.writeBigUInt64BE(BigInt(counter));
      const bytes=createHmac("sha1",key).update(buf).digest();
      const digits=(bytes.readUInt32BE(bytes[19]&15)&0x7fffffff)%1000000;
      return {counter,code:String(digits).padStart(6,"0")};
    }
    await new Promise(resolve=>setTimeout(resolve,30300-(now%30000)));
  }
}

(async()=>{
 const browser=await chromium.launch({executablePath:process.env.ERP_TEST_CHROMIUM || undefined,
   headless:true,chromiumSandbox:true,
   args:["--disable-background-networking","--host-resolver-rules=MAP * ~NOTFOUND"]});
 try {
  const errors=[];
  async function tab() {
    const page=await browser.newPage({locale:"uk-UA",serviceWorkers:"block"});
    page.setDefaultTimeout(20000);
    page.on("pageerror", e=>errors.push(e.name));
    await page.route("**/*",async route=>{
      try {await route.fulfill(await forward(route.request()));}
      catch(e) {errors.push(e.name);await route.abort().catch(()=>{});}
    });
    await page.goto(address);
    return page;
  }
  async function post(page,selector,endpoint,expected=200) {
    const response=page.waitForResponse(r=>r.url()===origin+"/api/v1/"+endpoint &&
      r.request().method()==="POST",{timeout:90000});
    await page.click(selector);
    assert.equal((await response).status(),expected);
  }
  async function login(page,user,secret,enrolled) {
    await page.locator("#login").waitFor();
    assert.equal(await page.inputValue("#email"),user.email);
    await page.fill("#password",user.password);
    await page.fill("#login-otp",enrolled.code);
    await post(page,"#login button.primary","auth/login",401);
    await page.locator("#login-error:not(:empty)").waitFor();
    assert.equal(await page.inputValue("#login-otp"),"");
    const fresh=await otp(secret,enrolled.counter);
    await page.fill("#password",user.password);
    await page.fill("#login-otp",fresh.code);
    await post(page,"#login button.primary","auth/login");
    await page.locator('[data-module="home"]').waitFor();
    assert.equal(page.url(),address);
    assert(await page.evaluate(()=>!localStorage.length && !sessionStorage.length));
  }
  const owner=await tab();
  step="owner setup";
  await owner.locator("#cloud-setup").waitFor();
  for(const [field,value] of Object.entries({
      company:"Тестове підприємство",edrpou:"00000001",day:"5",first:"Олена",last:"Приклад",
      email:admin.email,password:admin.password,confirm:admin.password,key:setup
  })) await owner.fill("#cloud-"+field,value);
  const adminSecret=await owner.inputValue("#cloud-secret");
  const adminCode=await otp(adminSecret);
  await owner.fill("#cloud-otp",adminCode.code);
  await post(owner,"#cloud-submit","cloud/setup");
  await owner.locator("#cloud-setup").waitFor({state:"detached"});
  step="owner OTP login";
  await login(owner,admin,adminSecret,adminCode);
  step="invite";
  await owner.click('[data-module="admin"]');
  await owner.click('[data-view="users"]');
  assert.equal(await owner.getByLabel("Адреса для працівників").inputValue(),address);
  await owner.click("#team-invite");
  await owner.fill("#team-first","Ірина");
  await owner.fill("#team-last","Працівниця");
  await owner.fill("#team-email",employee.email);
  await owner.selectOption("#team-role","seller");
  await owner.click("#team-submit");
  const invitation=await owner.inputValue("#team-code");
  await owner.click("#team-done");

  step="employee activation";
  const staff=await tab();
  await staff.setViewportSize({width:390,height:844});
  await staff.click("#team-accept");
  assert.equal(await staff.locator("#cloud-setup").count(),0);
  assert(await staff.evaluate(()=>document.documentElement.scrollWidth<=innerWidth+1));
  for(const [field,value] of Object.entries({
      email:employee.email,code:invitation,password:employee.password,confirm:employee.password
  })) await staff.fill("#accept-"+field,value);
  const secret=await staff.inputValue("#accept-secret");
  assert(secret!==adminSecret);
  const code=await otp(secret);
  await staff.fill("#accept-otp",code.code);
  await post(staff,"#accept-submit","team/activate");
  await staff.locator("#login").waitFor();
  assert.equal(await staff.inputValue("#accept-secret"),"");
  assert.equal(await staff.inputValue("#accept-code"),"");
  step="employee OTP login";
  await staff.setViewportSize({width:1350,height:900});
  await login(staff,employee,secret,code);
  await staff.click('[data-module="admin"]');
  await staff.locator('[data-view="rights"]').waitFor();
  assert.equal(await staff.locator('[data-view="users"], [data-view="copies"], #team-invite').count(),0);
  step="owner revocation";
  await owner.click("#refresh");
  const member=owner.locator('[data-team-state="active"]').filter({hasText:employee.email});
  await member.locator('[data-team-action="block"]').click();
  await owner.click("#team-submit");
  await owner.locator('[data-team-state="blocked"]').filter({hasText:employee.email}).waitFor();
  await staff.click("#refresh");
  await staff.locator("#login").waitFor();
  await owner.click("#exit");
  assert.deepEqual(errors,[]);
 } finally {await browser.close();}
})().catch(err=>{
  console.error(step,err.name,err.stack.match(/\[eval\]:\d+/)?.[0]||"");
  process.exitCode=1;
});
"""


def test_hosted_owner_invite_second_factor_and_revocation():
    with hosted() as (api, setup_key):
        assert api.base_url.host == "127.0.0.1" and api.base_url.port
        case = json.dumps({
            "worker": str(api.base_url),
            "setup": setup_key,
            "admin": {"email": "owner@example.com", "password": secrets.token_urlsafe(27)},
            "employee": {"email": "colleague@example.com", "password": secrets.token_urlsafe(27)},
        })
        env = {k: os.environ[k] for k in ("PATH", "HOME", "TMPDIR", "LANG", "NODE_PATH",
                                         "ERP_TEST_CHROMIUM") if k in os.environ}
        result = subprocess.run(["node", "-e", BROWSER], input=case, capture_output=True,
                                env=env, text=True, timeout=220)
        assert result.returncode == 0, result.stderr[-180:]

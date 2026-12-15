import {$,el,btn,icon,modal,close,message,loading,today} from "./desk_ui.js";
import {modules,render,edit} from "./desk_views.js";
import {cloudEntry} from "./desk_cloud.js";
import {activation} from "./desk_team.js";
import {home} from "./desk_home.js";
import {newCompany,roleName} from "./desk_admin.js";

let token="", context=null, epoch=0, controller=new AbortController();
let destination=["home"], creating=false;
const signal=()=>controller.signal;
function reset() {
  ++epoch;
  controller.abort();
  controller=new AbortController();
  $("dialog").inert=false;
  close();
  context=null;
  for(const name of ["content","navigation","notice","account","company"]) $(name).replaceChildren();
  document.title="Робоче місце · ERP";
}
function logout(note="") {
  token="";
  reset();
  $("shell").hidden=true;
  document.querySelector(".skip").hidden=true;
  resetActivation();
  $("login").reset();
  $("login-error").textContent=note;
  $("entry").hidden=false;
  $("email").focus();
}
function problem(status,body) {
  const hints={
    400:"Перевірте дані та стан документа.",
    401:"Сеанс завершено. Увійдіть знову.",
    403:"У вас немає доступу до цієї дії. Оновіть права або зверніться до адміністратора.",
    404:"Запис недоступний. Перевірте підприємство й вибрані дані.",
    409:"Запис уже існує або його стан змінився. Перевірте дані.",
    422:"Перевірте обов’язкові поля, дати й формат значень.",
    429:"Забагато запитів. Повторіть пізніше."
  };
  if(status===404 && body?.detail==="User not found") return "Користувача з цією поштою не знайдено.";
  if(status<500 && typeof body?.detail==="string" && /^[А-ЯІЇЄҐ]/u.test(body.detail) && body.detail.length<220) return body.detail;
  return hints[status] || "Сервіс тимчасово недоступний.";
}
async function request(path,method="GET",body) {
  const login=path==="/auth/login";
  const activate=path==="/team/activate";
  const startup=path==="/cloud/setup" || path==="/cloud/state";
  const safe=method==="GET" || login || path.endsWith("/reports/query");
  const session=epoch;
  let response, data;
  try {
    const headers={Accept:"application/json"};
    if(!login && !activate && !startup) headers.Authorization="Bearer "+token;
    if(body) headers["Content-Type"]="application/json";
    response=await fetch("/api/v1"+path,{method,headers,cache:"no-store",credentials:"omit",redirect:"error",
      signal:AbortSignal.any([signal(),AbortSignal.timeout(/\/(office-copies|opening-wizard\/post|cloud\/setup)$/.test(path)?165000:30000)]),body:body?JSON.stringify(body):undefined});
    if(response.status!==204) data=await response.json();
  } catch {
    const text=safe?"Немає відповіді сервера. Перевірте з’єднання.":"Результат невідомий. Закрийте форму й перевірте журнал перед повторною дією.";
    throw Object.assign(new Error(text),{uncertain:!safe});
  }
  if(epoch!==session) throw new Error("Сеанс змінено.");
  if(!response.ok) {
    if(activate && [400,401,403,404,409].includes(response.status)) throw new Error($("accept-otp")?
      "Перевірте пошту, код запрошення та свіжий код із застосунку. За потреби зверніться до адміністратора.":
      "Перевірте пошту й одноразовий код. Якщо строк дії коду минув, попросіть адміністратора видати новий.");
    if(activate && response.status===422) throw new Error("Перевірте пошту, формат коду й довжину пароля.");
    if(response.status===401 && !login && !startup) logout(problem(401));
    if(login && [401,403,422].includes(response.status)) throw new Error($("login-otp")?
      "Перевірте пошту, пароль і код із застосунку. Якщо ви вже використали цей код, дочекайтеся наступного.":
      "Перевірте пошту й пароль або стан облікового запису.");
    if(!safe && response.status>=500) throw Object.assign(new Error("Не вдалося підтвердити запис. Перевірте журнал перед повторною дією."),{uncertain:true});
    throw Object.assign(new Error(problem(response.status,data)),{status:response.status});
  }
  return data;
}
function nav(menu,ctx) {
  menu.replaceChildren();
  function add(m) {
    const b=btn(m.title,()=>{close();ctx.go(m.key);},"nav-item",m.icon);
    b.dataset.module=m.key;
    if(m.key===destination[0]) b.setAttribute("aria-current","page");
    menu.append(b);
  }
  add({key:"home",title:"Огляд",icon:"home"});
  for(const group of ["Довідники","Операції","Облік","Аналітика","Система"]) {
    const items=ctx.modules.filter(m=>m.group===group);
    if(!items.length) continue;
    if(group!=="Довідники") menu.append(el("h2","section",group));
    items.forEach(add);
  }
  if(ctx.can_create_company) menu.append(btn("Нове підприємство",()=>companyForm(ctx),"nav-item","plus"));
}
function find(ctx) {
  const box=modal("Перейти до розділу");
  const input=el("input");
  input.type="search";
  input.placeholder="Назва розділу або вкладки";
  input.setAttribute("aria-label",input.placeholder);
  const items=el("div","found");
  box.append(input,items);
  function paint() {
    items.replaceChildren();
    const q=input.value.trim().toLocaleLowerCase("uk");
    for(const m of ctx.modules) for(const v of m.views) {
      const title=m.title+" · "+v.title;
      if(title.toLocaleLowerCase("uk").includes(q)) {
        items.append(btn(title,()=>{close();ctx.go(m.key,v.key);},"nav-item",m.icon));
      }
    }
    if(!items.childElementCount) items.append(message("Немає збігів"));
  }
  input.oninput=paint;
  input.onkeydown=e=>{if(e.key==="Enter") items.querySelector("button")?.click();};
  paint(); input.focus();
}
function companyForm(ctx) {
  edit(ctx,newCompany,result=>load(result.id,["home"],"Підприємство створено."));
}
function profile(me,roles=[]) {
  const name=[me.first_name,me.last_name].filter(Boolean).join(" ");
  const initials=[me.first_name,me.last_name].map(v=>v?.[0]||"").join("");
  const names=roles.map(roleName).join(", ");
  const card=el("div","identity",el("strong","",name||me.email),el("small","muted",names||"Користувач"));
  card.title=names;
  $("account").replaceChildren(el("span","avatar",initials||"ERP"),card);
}
async function load(id=null,view=["home"],note="",period=today().slice(0,7)) {
  reset();
  const stamp=epoch;
  let page=0;
  const root=$("content");
  root.replaceChildren(loading());
  $("entry").hidden=true;
  $("shell").hidden=false;
  $("company").disabled=true;
  $("find").disabled=true;
  $("menu").disabled=true;
  document.querySelector(".skip").hidden=false;
  try {
    const [me,companies,access]=await Promise.all([request("/auth/me"),request("/companies/"),request("/desk/access")]);
    if(stamp!==epoch) return;
    const ctx={me,today:today(),period,...access};
    ctx.api=(path,...args)=>{
      if(stamp!==epoch || !token) throw new Error("Оберіть підприємство повторно.");
      if(path!=="/companies/" && path!=="/companies/"+ctx.company_id && !path.startsWith("/companies/"+ctx.company_id+"/")) throw new Error("Невірний контекст підприємства.");
      return request(path,...args);
    };
    profile(me);
    if(!companies.length) {
      root.replaceChildren(message("Поки немає доступних підприємств.",access.can_create_company?
        btn("Створити підприємство",()=>companyForm(ctx),"primary","plus"):el("p","","Зверніться до адміністратора підприємства.")));
      return;
    }
    for(const c of companies) {
      const duplicate=companies.some(other=>other.id!==c.id && other.name===c.name);
      $("company").add(new Option(c.name+(duplicate?" · №"+c.id:""),String(c.id)));
    }
    $("company").disabled=false;
    const company=id==null && companies.length===1?companies[0]:companies.find(c=>c.id===id);
    if(!company) {
      $("company").add(new Option("Оберіть підприємство",""),0);
      $("company").value="";
      $("company").options[0].disabled=true;
      const picker=el("div","pick",el("h1","","Оберіть підприємство"));
      for(const c of companies) picker.append(btn(c.name+" · "+(c.edrpou||"№"+c.id),()=>load(c.id),"panel","building"));
      if(ctx.can_create_company) picker.append(btn("Нове підприємство",()=>companyForm(ctx),"","plus"));
      root.replaceChildren(picker);
      return;
    }
    $("company").value=String(company.id);
    const rights=await request("/companies/"+company.id+"/desk");
    if(stamp!==epoch) return;
    if(rights.company_id!==company.id) throw new Error("Не вдалося звірити підприємство.");
    Object.assign(ctx,rights,{company});
    ctx.setPeriod=month=>{ctx.period=month;};
    ctx.modules=modules(ctx);
    ctx.saved=(_,cfg)=>cfg.refresh?load(company.id,destination,"Зміни збережено.",ctx.period):ctx.go(...destination,"Збережено.");
    ctx.go=async (key,tab,info="")=>{
      if(stamp!==epoch) return;
      const current=++page;
      ctx.today=today();
      const m=ctx.modules.find(item=>item.key===key);
      const v=m?.views.find(item=>item.key===tab)||m?.views[0];
      destination=[m?.key||"home",v?.key];
      document.title=(m?.title||"Огляд")+" · ERP";
      for(const item of $("navigation").querySelectorAll("[data-module]")) {
        if(item.dataset.module===destination[0]) item.setAttribute("aria-current","page");
        else item.removeAttribute("aria-current");
      }
      $("notice").textContent=info;
      root.setAttribute("aria-busy","true");
      try {
        const job=m?render(ctx,m,v):home(ctx);
        root.focus({preventScroll:true});
        window.scrollTo(0,0);
        await job;
      } catch {
        if(stamp===epoch && current===page) root.replaceChildren(message("Не вдалося відкрити розділ.",btn("Оновити",()=>load(company.id))));
      } finally {
        if(stamp===epoch && current===page) root.setAttribute("aria-busy","false");
      }
    };
    context=ctx;
    nav($("navigation"),ctx);
    profile(me,rights.roles);
    $("find").disabled=false;
    $("menu").disabled=false;
    ctx.go(view[0],view[1],note);
  } catch(err) {
    if(stamp===epoch) root.replaceChildren(message(err.message,btn("Спробувати ще",()=>load(id,view))));
  }
}
const resetActivation=activation(request,()=>creating);
$("login").onsubmit=async e=>{
  e.preventDefault();
  if(creating || $("login").hidden) return;
  creating=true;
  $("entry-status").textContent="";
  const b=$("login").querySelector("button");
  b.disabled=true;
  b.textContent="Вхід…";
  $("login-error").textContent="";
  try {
    const credentials={email:$("email").value.trim(),password:$("password").value};
    if($("login-otp")) credentials.otp=$("login-otp").value;
    const data=await request("/auth/login","POST",credentials);
    if(!data?.access_token) throw new Error("Сеанс не відкрито.");
    token=data.access_token;
    $("login").reset();
    await load();
  } catch(err) {
    $("password").value="";
    if($("login-otp")) $("login-otp").value="";
    $("login-error").textContent=err.message;
  } finally {
    creating=false;
    b.disabled=false;
    b.textContent="Увійти";
  }
};
$("company").onchange=()=>load(Number($("company").value));
$("symbol").append(icon("building"));
$("menu").append(icon("menu"));
$("menu").onclick=()=>{if(context) nav(modal("Розділи","drawer"),context);};
$("exit").append(icon("exit"));
$("exit").onclick=()=>logout();
$("refresh").append(icon("refresh"));
$("refresh").onclick=()=>load(context?.company_id,destination,"",context?.period);
$("find").append(icon("search"),el("span","","Пошук розділів"),el("kbd","","Ctrl K"));
$("find").onclick=()=>{if(context) find(context);};
document.addEventListener("keydown",e=>{
  if(context && (e.ctrlKey||e.metaKey) && e.key.toLowerCase()==="k" && !$("dialog").open) {
    e.preventDefault(); find(context);
  }
});
window.addEventListener("pagehide",()=>logout());
if(document.body.dataset.cloud==="enabled") cloudEntry(request);
else $("login").querySelector("button").disabled=false;

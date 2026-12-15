import {trade,tradeLookups} from "./desk_trade.js";
import {finance,financeLookups} from "./desk_finance.js";
import {admin} from "./desk_admin.js";
import {openingView} from "./desk_opening.js";
import {$,el,btn,tools,icon,modal,close,loading,message,allowed,rowsOf,dateText,amount,badge} from "./desk_ui.js";

const sources={...tradeLookups,...financeLookups};
export function modules(ctx) {
  const books=finance.map(m=>m.key==="ledger"?{...m,views:[...m.views,openingView]}:m);
  return [...trade,...books,...admin(ctx)].map(m=>({...m,views:m.views.filter(v=>allowed(v,ctx))}))
    .filter(m=>m.views.length);
}
const scope=(path,ctx)=>path.replace("{company_id}",String(ctx.company_id));
function read(ctx,cfg,values={}) {
  if(cfg.local) return cfg.local(ctx);
  let path=typeof cfg.path==="function"?cfg.path(values,ctx):scope(cfg.path,ctx);
  if(cfg.method==="POST") return ctx.api(path,"POST",cfg.body(values,ctx));
  if(typeof cfg.path==="string" && Object.keys(values).length) path+=(path.includes("?")?"&":"?")+new URLSearchParams(values);
  return ctx.api(path);
}
function options(ctx) {
  const cache=new Map();
  return async key=>{
    const source=sources[key];
    if(!source || !allowed(source,ctx)) return [];
    if(!cache.has(source.path)) cache.set(source.path,read(ctx,source));
    const data=await cache.get(source.path);
    return rowsOf(data,source,ctx).map(r=>[source.value?source.value(r):r.id, source.label?source.label(r):r.name]);
  };
}
function format(row,[key,,type],ctx,maps) {
  const value=typeof key==="function"?key(row,ctx):key.split(".").reduce((r,k)=>r?.[k],row);
  if(value==null || value==="") return "—";
  if(type?.lookup) return maps[type.lookup]?.get(value)??("№"+value);
  if(type==="money") return amount(value);
  if(type==="number") return new Intl.NumberFormat("uk-UA",{maximumFractionDigits:8}).format(String(value));
  if(type==="boolean" || (!type && typeof value==="boolean")) return value?"Так":"Ні";
  if(type==="date" || type==="datetime") return dateText(value,type==="datetime");
  if(type && typeof type==="object" && Object.hasOwn(type,value)) return type[value];
  return String(value);
}

function grid(target,columns,rows,title) {
  const bar=el("div","filters");
  const search=el("input");
  search.type="search";
  search.placeholder="Пошук у таблиці";
  search.setAttribute("aria-label",search.placeholder);
  bar.append(el("div","search",icon("search"),search));
  const select=[];
  for(const [i,[,label,type]] of columns.entries()) {
    if(type!=="boolean" && (typeof type!=="object" || type.lookup)) continue;
    const values=[...new Set(rows.map(r=>r[i]))].filter(v=>v!=="—");
    if(!values.length || values.length>30 || select.length>=3) continue;
    const control=el("select");
    control.setAttribute("aria-label","Фільтр · "+label);
    control.add(new Option(label+" · усі",""));
    values.forEach(v=>control.add(new Option(v,v)));
    select.push([i,control]);
    bar.append(control);
  }
  const scroller=el("div","scroll");
  scroller.tabIndex=0;
  scroller.setAttribute("role","region");
  scroller.setAttribute("aria-label",title);
  const pager=el("div","pager");
  const count=el("span","muted");
  count.setAttribute("role","status");
  const list=el("div","panel",bar,scroller,pager);
  let page=0, sort=-1, sign=1;
  const size=20;
  const numType=t=>t==="money" || t==="number";
  const collation=new Intl.Collator("uk",{numeric:true,sensitivity:"base"});
  function paint() {
    const term=search.value.toLocaleLowerCase("uk").trim();
    const filtered=rows.filter(r=>select.every(([i,s])=>!s.value || r[i]===s.value)
      && (!term || r.some(v=>String(v).toLocaleLowerCase("uk").includes(term))));
    if(sort!==-1) {
      const type=columns[sort][2];
      const byValue=s=>numType(type)?s.replace(/\s/g,"").replace(",","."):s;
      filtered.sort((a,b)=>{
        const x=byValue(a[sort]), y=byValue(b[sort]);
        if(x==="—" || y==="—") return Number(x==="—")-Number(y==="—");
        if(numType(type)) {
          const fixed=value=>{
            const [whole,fraction=""]=value.split(".");
            return BigInt(whole+fraction.padEnd(8,"0"));
          };
          return (fixed(x)>fixed(y)?1:fixed(x)<fixed(y)?-1:0)*sign;
        }
        if(type==="date" || type==="datetime") {
          const order=v=>v.replace(/^(\d+)\.(\d+)\.(\d+)/,"$3$2$1");
          return collation.compare(order(x),order(y))*sign;
        }
        return collation.compare(x,y)*sign;
      });
    }
    const start=page*size;
    const head=el("tr");
    columns.forEach(([,label,type],i)=>{
      const b=btn(label+(sort===i?(sign===1?" ↑":" ↓"):""),()=>{
        sign=sort===i?-sign:1; sort=i; page=0; paint();
        scroller.querySelectorAll("th button")[i].focus();
      },"order");
      const th=el("th",numType(type)?"num":"",b);
      th.scope="col";
      if(sort===i) th.setAttribute("aria-sort",sign===1?"ascending":"descending");
      head.append(th);
    });
    const body=el("tbody");
    for(const row of filtered.slice(start,start+size)) {
      const tr=el("tr");
      row.forEach((value,i)=>{
        const [,label,type]=columns[i];
        tr.append(el("td",numType(type)?"num":"",/^(Стан|Статус|Активність|Реєстрація)$/.test(label)?badge(value):value));
      });
      body.append(tr);
    }
    const table=el("table","",el("thead","",head),body);
    table.setAttribute("aria-label",title);
    scroller.replaceChildren(filtered.length?table:message("Збігів немає",btn("Очистити фільтри",()=>{
      search.value=""; select.forEach(([,s])=>s.value=""); reset(); search.focus();
    })));
    count.textContent=filtered.length?(start+1)+"–"+Math.min(filtered.length,start+size)+" із "+filtered.length:"0 із "+rows.length;
    const back=tools("Попередня сторінка",()=>{page--;paint();scroller.focus();},"prev");
    const next=tools("Наступна сторінка",()=>{page++;paint();scroller.focus();},"next");
    back.disabled=page===0; next.disabled=filtered.length<=start+size;
    pager.replaceChildren(count);
    if(filtered.length>size) pager.append(el("div","actions",back,next));
  }
  const reset=()=>{page=0;paint();};
  search.addEventListener("input",reset);
  select.forEach(([,s])=>s.addEventListener("change",reset));
  paint();
  target.replaceChildren(list);
}

async function prepare(fields,ctx,getOptions) {
  return Promise.all(fields.map(async f=>{
    if(f.fields) return {...f,fields:await prepare(f.fields,ctx,getOptions)};
    if(!f.lookup) return f;
    if(!allowed(sources[f.lookup],ctx) && !f.required) return null;
    return {...f,type:"select",options:await getOptions(f.lookup)};
  })).then(all=>all.filter(Boolean));
}
function fieldsInto(box,fields,ctx) {
  const getters=[];
  for(const f of fields) {
    if(f.type==="lines") {
      const wrap=el("div","span");
      const parts=new Map();
      function add() {
        const card=el("fieldset","line");
        const legend=el("legend","","Позиція");
        const remove=tools("Прибрати позицію",()=>{
          if(parts.size===1) return;
          parts.delete(card);
          card.remove();
          update();
          plus.focus();
        },"close");
        card.append(legend,remove);
        parts.set(card,fieldsInto(card,f.fields,ctx));
        wrap.append(card);
        update();
        if(card.isConnected) card.querySelector("input,select")?.focus();
      }
      function update() {
        [...parts.keys()].forEach((card,i)=>{
          card.querySelector("legend").textContent="Позиція "+(i+1);
          card.querySelector("button").disabled=parts.size===1;
        });
      }
      const plus=btn("Додати позицію",add,"addline","plus");
      add();
      box.append(wrap,plus);
      getters.push(values=>{values[f.name]=Array.from(parts.values(),get=>get());});
      continue;
    }
    const type=f.type || "text";
    const field=el(type==="select"?"select":type==="textarea"?"textarea":"input");
    const label=el("label",type==="textarea"?"span":"",f.label+(f.required?" *":""),field);
    field.name=f.name;
    if(type==="select") {
      field.add(new Option(f.options.length?"Оберіть…":"Немає доступних записів",""));
      for(const [value,title] of f.options) field.add(new Option(title,String(value)));
    } else if(type!=="textarea") field.type=type==="integer"?"number":type==="decimal"?"text":type;
    if(type==="decimal") field.inputMode="decimal";
    for(const key of ["min","max","step","maxLength","pattern","placeholder","required"])
      if(f[key]!=null) field[key]=f[key];
    if(type==="checkbox") field.checked=!!f.value;
    else if(f.value!=null) field.value=f.value==="today"?ctx.today:String(f.value);
    if(f.hint) label.append(el("small","muted",f.hint));
    box.append(label);
    getters.push(values=>{
      const v=field.value.trim();
      const invalid=text=>{field.focus();throw new Error(f.label+" · "+text);};
      if(type==="checkbox") values[f.name]=field.checked;
      else if(!v) {
        if(f.required) invalid("заповніть поле.");
      } else if(type==="select") {
        const pair=f.options.find(([id])=>String(id)===v);
        if(!pair) invalid("виберіть значення у списку.");
        values[f.name]=pair[0];
      } else if(type==="integer" || type==="number") {
        if(!Number.isFinite(+v) || (type==="integer" && !Number.isSafeInteger(+v))) invalid("перевірте число.");
        values[f.name]=+v;
      } else if(type==="decimal") {
        const n=v.replace(",",".");
        const precision=String(f.step||"0.01").split(".")[1]?.length||0;
        if(!/^-?\d+(\.\d+)?$/.test(n) || (n.split(".")[1]||"").length>precision ||
           +n<Number(f.min) || +n>Number(f.max)) invalid("перевірте значення. Знаків після коми до "+precision+".");
        values[f.name]=n;
      } else values[f.name]=v;
    });
  }
  return ()=>{
    const result={};
    for(const get of getters) get(result);
    return result;
  };
}

export async function edit(ctx,cfg,after) {
  if(!allowed(cfg,ctx)) return;
  const box=modal(cfg.title,"sheet");
  box.append(loading());
  try {
    const fields=await prepare(cfg.fields,ctx,options(ctx));
    if(!box.isConnected) return;
    const form=el("form","entry-form");
    form.autocomplete="off";
    const readValues=fieldsInto(form,fields,ctx);
    const submit=el("button","primary",cfg.submit||"Зберегти");
    submit.type="submit";
    const error=el("div","error span");
    error.setAttribute("role","alert");
    const dialog=$("dialog");
    form.append(error,el("div","foot span",btn("Скасувати",close),submit));
    box.replaceChildren(el("p","context",ctx.company?.name || "Нове підприємство",
      " · * обов’язкові поля"),form);
    if(cfg.hint) form.prepend(el("p","span",cfg.hint));
    form.querySelector("input,textarea,select")?.focus();
    let pending=false;
    form.onsubmit=async e=>{
      e.preventDefault();
      if(pending || !box.isConnected) return;
      error.textContent="";
      try {
        const values=readValues();
        const body=cfg.body?cfg.body(values,ctx):values;
        const path=typeof cfg.path==="function"?cfg.path(values,ctx):scope(cfg.path,ctx);
        if(cfg.confirm && !window.confirm(cfg.confirm(values,ctx))) return;
        pending=true;
        dialog.inert=true;
        dialog.oncancel=e=>e.preventDefault();
        submit.textContent="Збереження…";
        const result=await ctx.api(path,cfg.method||"POST",body);
        if(!box.isConnected) return;
        dialog.inert=false;
        close();
        after(result);
      } catch(err) {
        if(!box.isConnected) return;
        pending=false;
        dialog.inert=false;
        dialog.oncancel=e=>{e.preventDefault();close();};
        submit.textContent=cfg.submit||"Зберегти";
        error.textContent=err.message;
        if(err.uncertain) submit.disabled=true;
        error.scrollIntoView({block:"nearest"});
      } finally {
        if(!box.isConnected && !dialog.open) dialog.inert=false;
      }
    };
  } catch(err) {
    if(box.isConnected) box.replaceChildren(message(err.message,btn("Спробувати ще",()=>edit(ctx,cfg,after))));
  }
}

export function linkTo([label,url],ctx) {
  const link=el("a","link",label,icon("up"));
  link.href=scope(url,ctx);
  link.target="_blank";
  link.rel="noopener noreferrer";
  link.title="Відкрити окрему панель у новій вкладці. Потрібен вхід.";
  return link;
}
export async function render(ctx,m,v) {
  const target=$("content");
  const header=el("div","heading",el("h1","",m.title));
  if(v.create && allowed(v.create,ctx)) {
    const b=btn(v.create.title,()=>edit(ctx,v.create,result=>ctx.saved(result,v.create)),"primary","plus");
    b.id="new";
    header.append(b);
  }
  const tabs=el("div","tabs");
  for(const tab of m.views) {
    const b=btn(tab.title,()=>ctx.go(m.key,tab.key));
    b.dataset.view=tab.key;
    if(tab.key===v.key) b.setAttribute("aria-current","page");
    tabs.append(b);
  }
  const filters=el("form","filters server");
  const region=el("div","results",loading());
  const links=el("div","links");
  for(const link of v.links||[]) if(allowed(link[2],ctx)) links.append(linkTo(link,ctx));
  target.replaceChildren(header,tabs,links,filters,region);
  if(v.hint) tabs.after(el("p","muted",v.hint));
  const get=options(ctx);
  let seq=0;
  async function load(values) {
    const id=++seq;
    region.replaceChildren(loading());
    try {
      if(!v.path && !v.local) {region.replaceChildren();return;}
      const data=await read(ctx,v,values);
      if(!region.isConnected || id!==seq) return;
      const records=rowsOf(data,v,ctx);
      if(records.length) {
        const maps={};
        const keys=new Set(v.columns.map(col=>col[2]?.lookup).filter(Boolean));
        await Promise.all([...keys].map(async k=>{maps[k]=new Map(await get(k));}));
        if(!region.isConnected || id!==seq) return;
        grid(region,v.columns,records.map(r=>v.columns.map(c=>format(r,c,ctx,maps))),v.title);
      } else region.replaceChildren(message("Поки немає записів"));
      if(Array.isArray(data?.issues) && data.issues.length) region.prepend(el("p","warning",
        "Зауважень за період — "+data.issues.length+". Перевірте дані перед використанням звіту."));
      if(Array.isArray(data?.warnings)) for(const item of data.warnings) {
        region.prepend(el("p","warning",typeof item==="string"?item:item.message||"Є зауваження до даних."));
      }
    } catch(err) {
      if(region.isConnected && id===seq) region.replaceChildren(message(err.message,btn("Повторити",()=>load(values))));
    }
  }
  try {
    if(v.render) return await v.render(ctx,region,get);
    if(v.filters) {
      const values=fieldsInto(filters,await prepare(v.filters,ctx,get),ctx);
      if(!region.isConnected) return;
      const apply=el("button","primary","Показати");
      apply.type="submit";
      filters.append(apply);
      filters.onsubmit=e=>{
        e.preventDefault();
        try {load(values());} catch(err){region.replaceChildren(message(err.message));}
      };
      if(!filters.checkValidity()) {region.replaceChildren(message("Заповніть фільтри й натисніть «Показати»."));return;}
      await load(values());
    } else await load({});
  } catch(err) {
    if(region.isConnected) region.replaceChildren(message(err.message,btn("Повторити",()=>ctx.go(m.key,v.key))));
  }
}

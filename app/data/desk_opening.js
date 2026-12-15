// Opening balances stay in the current company context until an explicit, verified posting.
import {el,btn,tools,icon,amount,dateText,loading,message} from "./desk_ui.js";

export const openingView={
  key:"opening",title:"Початкові залишки",render:openWizard,
  permission:["accounts.read","journal_entries.read","reports.read","accounting.periods.read",
    "products.read","warehouse.read","counterparties.read","contracts.read","counterparty_open_items.read","documents.read"],
};

const drafts=new WeakMap();
const identified=(node,id)=>Object.assign(node,{id:"ob-"+id});
const field=(name,title,options={})=>({name,title,...options});
const byName=items=>new Map(items.map(row=>[row.id,row.name]));
const labelled=(items,key)=>new Map(items.map(r=>[r.id,[r[key],r.name].filter(Boolean).join(" · ")]));
const debtTypes=new Map([["receivable","Покупець винен нам"],["payable","Ми винні постачальнику"]]);
const phaseNames=["Відомість","Деталі","Звірка"];
const statusNames={draft:"Чернетка",posted:"Проведено",reversed:"Сторновано"};

// Parse decimal strings exactly, including properly grouped Ukrainian amounts.
function decimal(value,scale=2) {
  const text=String(value??"").trim().replace(",",".");
  if(!/^(?:\d+|\d{1,3}(?:[ \u00a0\u202f]\d{3})+)(?:\.\d+)?$/.test(text)) return null;
  const [whole,fraction=""]=text.replace(/\s/g,"").split(".");
  if(fraction.length>scale) return null;
  return BigInt(whole+fraction.padEnd(scale,"0"));
}
function exact(n,scale=2) {
  const digits=String(n<0n?-n:n).padStart(scale+1,"0");
  return (n<0n?"-":"")+digits.slice(0,-scale)+"."+digits.slice(-scale);
}
const uah=n=>amount(exact(n));
const sum=(rows,key)=>rows.reduce((s,row)=>s+(decimal(row[key])??0n),0n);
const accountSum=(lines,id,key)=>sum(lines.filter(r=>r.account_id===id),key);

function table(title,columns,rows) {
  const head=el("tr","",...columns.map(t=>el("th","",t)));
  const body=el("tbody","",...rows.map(row=>el("tr","",...row.map(value=>el("td","",value)))));
  const box=el("div","ob-grid",el("table","",el("caption","",title),el("thead","",head),body));
  box.tabIndex=0;
  return box;
}

function breakdown(data,refs) {
  const lookup=(key,id)=>refs[key].get(id) || "№"+id;
  const list=el("div","ob-breakdown");
  list.append(table("Залишки за рахунками, грн",["Рахунок","Дебет","Кредит"],data.lines.map(row=>
    [lookup("accounts",row.account_id),amount(row.debit),amount(row.credit)])));
  const format4=n=>new Intl.NumberFormat("uk-UA",{maximumFractionDigits:4}).format(String(n));
  if(data.stock?.length) list.append(table("Запаси",["Номенклатура","Склад","Кількість","Ціна, грн"],data.stock.map(row=>
    [lookup("products",row.product_id),lookup("warehouses",row.warehouse_id),format4(row.quantity),format4(row.unit_cost)])));
  if(data.debts?.length) list.append(table("Заборгованість",["Вид","Контрагент","Документ","Договір","Строк","Сума, грн"],data.debts.map(row=>
    [debtTypes.get(row.item_type),lookup("parties",row.counterparty_id),row.reference+" · "+dateText(row.document_date),
      row.contract_id?lookup("contracts",row.contract_id):"—",dateText(row.due_date),amount(row.amount)])));
  if(data.fixed_assets?.length) list.append(table("Основні засоби",["Картка","Придбано","Введено","Вартість, грн","Знос, грн"],data.fixed_assets.map(row=>
    [lookup("assets",row.fixed_asset_id),dateText(row.acquisition_date),dateText(row.in_service_date),
      amount(row.original_cost),amount(row.accumulated_depreciation)])));
  return list;
}

function history(data,refs,refresh,postedId) {
  const list=el("section","panel ob-box",el("div","panel-head",el("h2","","Історія залишків"),
    btn("Оновити звірку",refresh,"","refresh")));
  list.dataset.ob="history";
  for(const entry of data.history) {
    const posted=entry.status==="posted";
    const verified=posted && entry.source_debit!=null && entry.source_credit!=null;
    const state=verified?(entry.matched?"Звірено":"Є розбіжності"):"Звірка недоступна";
    const summary=el("summary","",dateText(entry.opening_date)+" · Запис №"+entry.journal_entry_id+" · ",
      statusNames[entry.status]||"Невідомий стан"," ",el("span","badge "+(verified?(entry.matched?"good":"bad"):""),state));
    const details=el("details","",summary,el("p","",entry.description||"Джерело не вказано"));
    if(entry.source_debit!=null && entry.source_credit!=null) {
      details.append(comparison(entry,entry));
    } else {
      details.append(el("p","muted","Немає контрольних сум зі старої відомості. Дебет "+amount(entry.debit)+
        " грн, кредит "+amount(entry.credit)+" грн."));
    }
    details.append(breakdown(entry,refs));
    details.open=entry.id===postedId || data.history.length===1;
    list.append(details);
  }
  return list;
}

function comparison(input,actual,roles,refs) {
  const rows=[];
  let matches=true;
  function compare(label,source,recorded) {
    const a=decimal(source),b=decimal(recorded);
    const ok=a!==null && b!==null && a===b;
    matches &&=ok;
    rows.push([label,amount(source),amount(recorded),el("span","badge "+(ok?"good":"bad"),
      ok?"Збіг":a===null || b===null?"Немає суми":uah(b-a))]);
  }
  compare("Дебет",input.source_debit,actual.debit);
  compare("Кредит",input.source_credit,actual.credit);
  if(roles) {
    for(const [role,title,side] of [["stock","Запаси","debit"],["receivable","Покупці","debit"],["payable","Постачальники","credit"]]) {
      const expected=accountSum(input.lines,roles[role],side);
      if(expected || decimal(actual[role])) compare(title+" · "+(refs.accounts.get(roles[role])||""),exact(expected),actual[role]);
    }
    for(const [role,title,side,key] of [["asset_account_id","Засоби","debit","original_cost"],
          ["depreciation_account_id","Знос","credit","accumulated_depreciation"]]) {
      const byAccount=new Map();
      for(const row of input.fixed_assets) {
        const id=refs.cards.get(row.fixed_asset_id)?.[role];
        byAccount.set(id,(byAccount.get(id)||0n)+decimal(row[key]));
      }
      for(const [id,n] of byAccount) {
        const expected=accountSum(input.lines,id,side);
        if(n || expected) compare(title+" · "+(refs.accounts.get(id)||"—"),exact(expected),exact(n));
      }
    }
  }
  const result=table("Контрольні суми, грн",["Показник","За джерелом","В ERP","Різниця"],rows);
  result.dataset.matched=String(matches);
  return result;
}

function control(record,def) {
  const input=el(def.options?"select":"input");
  input.name=def.name;
  if(def.id) identified(input,def.id);
  if(def.options) {
    input.add(new Option(def.optional?"Без договору":"Оберіть…",""));
    for(const [id,title] of def.options) input.add(new Option(title,String(id)));
  } else {
    input.type=def.type||"text";
    if(def.max) input.max=def.max;
    if(def.scale) {input.inputMode="decimal";input.maxLength=36;}
    if(def.hint) input.placeholder=def.hint;
    if(def.limit) input.maxLength=def.limit;
  }
  input.required=!def.optional;
  input.value=record[def.name]??"";
  const update=()=>{record[def.name]=input.value;input.setCustomValidity("");};
  input.addEventListener("input",update);
  input.addEventListener("change",update);
  const label=el("label",def.cls||"",def.title,input);
  function read() {
    const invalid=text=>{
      input.setCustomValidity(text);
      input.reportValidity();
      throw new Error(def.title+" · "+text);
    };
    const value=input.value.trim();
    if(!value) {
      if(!def.optional) invalid("Заповніть поле.");
      return def.scale?"0.00":null;
    }
    if(def.options) return def.name==="item_type"?value:Number(value);
    if(def.scale) {
      const n=decimal(value,def.scale);
      if(n===null || n>=10n**BigInt(def.digits||18)) invalid("Допустимо до "+((def.digits||18)-def.scale)+" цифр перед комою й до "+def.scale+" після неї.");
      if(!def.zero && !n) invalid("Укажіть суму або кількість більше нуля.");
      return exact(n,def.scale);
    }
    return value;
  }
  return {label,input,read};
}

function group(record,defs) {
  const controls=Object.fromEntries(defs.map(def=>[def.name,control(record,def)]));
  const read=()=>Object.fromEntries(Object.entries(controls).map(([name,c])=>[name,c.read()]));
  return {controls,labels:Object.values(controls).map(c=>c.label),read};
}

function lines(kind,items,defs,action,onchange=()=>{}) {
  const box=el("div","ob-rows");
  const collection=new Map();
  const minimum=kind==="line"?2:0;
  const add=identified(btn(action,()=>{
    const row={};
    items.push(row);
    append(row);
    collection.get(row).card.querySelector("select,input").focus();
  },"","plus"),"add-"+kind);
  function refresh() {
    add.disabled=items.length>=1000;
    for(const {remove} of collection.values()) remove.disabled=items.length<=minimum;
    onchange();
  }
  function append(row) {
    const entry=group(row,defs);
    if(kind==="debt") {
      const {counterparty_id:party,contract_id:contract}=entry.controls;
      const contracts=defs.find(d=>d.name==="contract_id").contracts;
      function chooseContract() {
        const input=contract.input;
        input.replaceChildren(new Option("Без договору",""));
        for(const c of contracts) if(c.counterparty_id===Number(party.input.value)) {
          input.add(new Option(c.number+" · №"+c.id,String(c.id)));
        }
        input.disabled=!party.input.value;
        input.value=row.contract_id||"";
        if(row.contract_id && !input.value) {
          input.add(new Option("Перевірте договір",row.contract_id,true,true));
          input.setCustomValidity("Оберіть чинний запис або «Без договору».");
        }
      }
      party.input.addEventListener("change",()=>{
        row.contract_id="";
        contract.input.setCustomValidity("");
        chooseContract();
      });
      chooseContract();
    }
    const remove=tools("Прибрати рядок",()=>{
      if(items.length<=minimum) return;
      items.splice(items.indexOf(row),1);
      card.remove();
      collection.delete(row);
      refresh();
      add.focus();
    },"close");
    const card=el("div","ob-row ob-"+kind,...entry.labels,remove);
    card.dataset.ob=kind;
    collection.set(row,{...entry,card,remove});
    box.append(card);
  }
  for(const row of items) append(row);
  box.addEventListener("input",onchange);
  refresh();
  return {box,add,read:()=>[...collection.values()].map(entry=>entry.read())};
}

async function openWizard(ctx,target) {
  const api="/companies/"+ctx.company_id+"/opening-wizard";
  const refresh=()=>ctx.go("ledger","opening");
  const data=await ctx.api(api);
  if(!target.isConnected) return;
  const refs={
    accounts:labelled(data.accounts,"code"),products:labelled(data.products,"sku"),warehouses:byName(data.warehouses),
    parties:byName(data.counterparties),contracts:new Map(data.contracts.map(r=>[r.id,r.number])),
    assets:labelled(data.fixed_assets,"inventory_number"),cards:new Map(data.fixed_assets.map(r=>[r.id,r])),
  };
  const page=el("div","ob");
  target.replaceChildren(page);
  const draft=drafts.get(ctx)||{lines:[{},{}],stock:[],debts:[],fixed_assets:[]};
  const completed=draft.postedId;
  if(completed) {
    page.append(el("p","ob-ok","Залишки проведено. Звірте збережений запис у таблиці нижче."));
    if(ctx.office_copies) page.append(el("div","panel-head",
      el("p","muted","ERP автоматично запитала копію після проведення. Перевірте, чи збережено останній архів."),
      btn("Перевірити резервні копії",()=>ctx.go("admin","copies"),"","shield")));
  }
  if(data.history.length) page.append(history(data,refs,refresh,completed));
  if(completed || data.blocked_reason) {
    drafts.delete(ctx);
    if(!completed) page.prepend(el("p","warning",data.blocked_reason));
    page.append(el("div","actions",btn("Журнал проводок",()=>ctx.go("ledger","journal"),"","ledger"),
      btn("Оборотно-сальдова відомість",()=>ctx.go("reports","trial"),"","reports")));
    return;
  }
  drafts.set(ctx,draft);
  if(!data.can_post) page.append(el("p","warning","Доступна попередня звірка. Для проведення потрібні права на створення та проведення записів."));
  const frame=el("section","panel ob-box");
  const steps=el("ol","ob-steps",...phaseNames.map((name,index)=>el("li","",el("b","",String(index+1)),name)));
  const content=el("div","ob-section");
  const alert=el("p","error");
  alert.setAttribute("role","alert");
  frame.append(el("div","panel-head",el("h2","","Початкові залишки"),el("span","muted",ctx.company.name+" · грн")),steps,content,alert);
  page.append(frame);
  function stage(index) {
    [...steps.children].forEach((item,i)=>{
      if(i===index) item.setAttribute("aria-current","step");
      else item.removeAttribute("aria-current");
    });
    alert.textContent="";
    content.replaceChildren();
    if(index || draft.step) frame.scrollIntoView({block:"start"});
    draft.step=index;
  }

  const source=group(draft,[
    field("opening_date","Дата перенесення",{id:"date",type:"date",max:ctx.today}),
    field("description","Джерело залишків",{id:"source",limit:500,hint:"Назва, номер і дата відомості"}),
    field("source_debit","Дебет за відомістю, грн",{id:"debit",scale:2,digits:21,zero:true,hint:"0,00"}),
    field("source_credit","Кредит за відомістю, грн",{id:"credit",scale:2,digits:21,zero:true,hint:"0,00"}),
  ]);
  const date=source.controls.opening_date.input;
  date.min="2000-01-01";
  const period=identified(el("input"),"period");
  period.type="checkbox";
  const periodBox=el("div","ob-period");
  let periodDate;
  function month() {
    if(date.value===periodDate) return;
    periodDate=date.value;
    periodBox.replaceChildren();
    period.checked=false;
    if(!date.value || !date.validity.valid) return;
    const match=data.periods.find(p=>p.start_date<=date.value && p.end_date>=date.value);
    const label=dateText(date.value).slice(3);
    if(match) {
      periodBox.append(match.open?el("span","positive","Період відкрито"):el("p","warning","Цей період закритий або заблокований."));
    } else if(data.can_open_period) {
      periodBox.append(el("label","ob-check",period,"Створити обліковий період за "+label+" під час проведення залишків"));
    } else {
      periodBox.append(el("p","warning","Для проведення попросіть відповідальну особу відкрити період за "+label+"."));
    }
  }
  date.addEventListener("input",month);
  date.addEventListener("change",month);
  month();
  const totals=el("div","ob-totals");
  function updateTotals() {
    const debit=sum(draft.lines,"debit"),credit=sum(draft.lines,"credit");
    const invalid=draft.lines.some(row=>["debit","credit"].some(k=>row[k] && decimal(row[k])===null));
    const metric=(title,n)=>el("div","",el("small","",title),el("strong","",invalid?"—":uah(n)));
    totals.replaceChildren(metric("Дебет, грн",debit),metric("Кредит, грн",credit),metric("Різниця, грн",debit-credit));
    totals.classList.toggle("ob-gap",invalid || debit!==credit);
  }
  const ledger=lines("line",draft.lines,[
    field("account_id","Рахунок",{options:refs.accounts,cls:"ob-wide"}),
    field("debit","Дебет, грн",{scale:2,optional:true,zero:true,hint:"0,00"}),
    field("credit","Кредит, грн",{scale:2,optional:true,zero:true,hint:"0,00"}),
  ],"Додати рахунок",updateTotals);
  const entry=el("form","ob-form");
  entry.autocomplete="off";
  const next=identified(el("button","primary","Далі",icon("next")),"details");
  next.type="submit";
  entry.append(el("p","muted","Перенесіть обидва підсумки з попередньої оборотно-сальдової відомості. Далі внесіть суми за рахунками."),
    el("details","ob-scope",el("summary","","Що переносить майстер"),
      el("p","","Одне проведення на дату переходу об’єднає всі залишки. На другому кроці можна вказати запаси за товарами й складами, борги за документами та основні засоби за картками."),
      el("p","","Сума на рахунку зарплати відображається в бухгалтерії. Борги за окремими працівниками потрібно перенести через зарплатний облік. Рахунки фізичних кас мають окремі перевірки.")),
    el("div","ob-meta",...source.labels),periodBox,el("h3","","Залишки за рахунками"),
    el("p","muted","По одному боці на рядок. Якщо є товари, борги або основні засоби, внесіть також їхні рахунки. Деталі додасте на наступному кроці."),
    ledger.box,ledger.add,totals,
    el("div","ob-nav",el("small","","До проведення введені дані зберігаються лише в цій вкладці, доки ви в підприємстві."),next));
  function start() {
    stage(0);
    content.append(entry);
  }

  const assets=data.fixed_assets.filter(a=>["draft","ready_for_commissioning"].includes(a.status));
  const cardChoices=new Map(assets.map(a=>{
    const code=id=>refs.accounts.get(id)?.split(" · ")[0]||"—";
    return [a.id,refs.assets.get(a.id)+" · Дт "+code(a.asset_account_id)+" · Кт "+code(a.depreciation_account_id)];
  }));
  const stock=lines("stock",draft.stock,[
    field("product_id","Товар",{options:refs.products}),field("warehouse_id","Склад",{options:refs.warehouses}),
    field("quantity","Кількість",{scale:4}),field("unit_cost","Ціна за одиницю, грн",{scale:4,zero:true}),
  ],"Додати товар");
  const debts=lines("debt",draft.debts,[
    field("item_type","Вид боргу",{options:debtTypes}),
    field("counterparty_id","Контрагент",{options:refs.parties}),
    field("contract_id","Договір у гривні",{optional:true,options:new Map(),contracts:data.contracts}),
    field("reference","Документ",{limit:255}),field("document_date","Дата документа",{type:"date"}),
    field("due_date","Строк оплати",{type:"date"}),field("amount","Сума, грн",{scale:2}),
  ],"Додати борг");
  const fixed=lines("asset",draft.fixed_assets,[
    field("fixed_asset_id","Картка об’єкта",{options:cardChoices,cls:"ob-wide"}),
    field("acquisition_date","Дата придбання",{type:"date"}),field("in_service_date","Дата введення",{type:"date"}),
    field("original_cost","Первісна вартість, грн",{scale:2}),
    field("accumulated_depreciation","Накопичений знос, грн",{scale:2,zero:true}),
  ],"Додати основний засіб");
  const detail=el("form","ob-form");
  detail.autocomplete="off";
  let first;
  function account(role,side) {
    const id=data.roles[role];
    return (side==="debit"?"Дт ":"Кт ")+(refs.accounts.get(id)||"—")+" · "+uah(accountSum(first.lines,id,side))+" грн";
  }
  function block(name,section,help,missing) {
    section.add.disabled=!!missing || section.box.childElementCount>=1000;
    return el("div","ob-block",el("h3","",name),el("p","muted",help),section.box,
      missing?el("p","ob-help",missing):null,section.add);
  }
  const preview=identified(el("button","primary","Звірити залишки"),"preview");
  preview.type="submit";
  function details() {
    stage(1);
    detail.replaceChildren(
      el("p","muted","Додайте розшифрування за наявності залишків. Для інших рахунків перейдіть одразу до звірки."),
      block("Запаси",stock,account("stock","debit"),(!refs.products.size || !refs.warehouses.size) &&
        "Спочатку додайте номенклатуру в довідниках і склад у розділі «Склад»."),
      block("Заборгованість",debts,account("receivable","debit")+" · "+account("payable","credit"),
        !refs.parties.size && "Спочатку додайте контрагента в довідниках."),
      block("Основні засоби",fixed,"Звірте рахунки активу й зносу з карткою кожного об’єкта.",
        !assets.length && "Спочатку створіть картку в розділі «Основні засоби»."),
      el("div","ob-nav",btn("Назад",start),preview));
    content.append(detail);
  }
  entry.onsubmit=e=>{
    e.preventDefault();
    alert.textContent="";
    try {
      first={...source.read(),open_period:period.checked,lines:ledger.read()};
      for(const [i,row] of first.lines.entries()) {
        if(!!decimal(row.debit)===!!decimal(row.credit)) throw new Error("Рядок "+(i+1)+" · Заповніть лише дебет або лише кредит додатною сумою.");
      }
      details();
    } catch(err) {alert.textContent=err.message;alert.scrollIntoView({block:"nearest"});}
  };
  detail.onsubmit=async e=>{
    e.preventDefault();
    if(detail.inert) return;
    alert.textContent="";
    try {
      const input={...first,stock:stock.read(),debts:debts.read(),fixed_assets:fixed.read()};
      if(input.debts.some(d=>d.due_date<d.document_date)) throw new Error("Строк оплати передує даті документа.");
      for(const row of input.fixed_assets) {
        if(row.in_service_date<row.acquisition_date) throw new Error("Дата введення передує даті придбання.");
        if(decimal(row.original_cost)<decimal(row.accumulated_depreciation)) throw new Error("Знос перевищує первісну вартість.");
      }
      preview.textContent="Звіряємо…";
      detail.inert=true;
      const result=await ctx.api(api+"/preview","POST",input);
      if(page.isConnected) check(input,result);
    } catch(err) {
      alert.textContent=err.uncertain?"Не вдалося отримати звірку. Запис не проводився. Спробуйте ще.":err.message;
      alert.scrollIntoView({block:"nearest"});
    } finally {
      preview.textContent="Звірити залишки";
      detail.inert=false;
    }
  };
  start();

  function check(input,result) {
    stage(2);
    const tableCheck=comparison(input,result,data.roles,refs);
    const balanced=result.difference==="0.00" && tableCheck.dataset.matched==="true";
    const ready=balanced && !result.errors.length && !!result.token;
    const review=el("div","ob-form",
      el("p","",dateText(input.opening_date)+" · "+input.description),
      el("p",ready?"ob-ok":"warning",ready?"Контрольні суми збігаються. Перевірте рахунки та деталі перед проведенням.":
        "Перевірте розбіжності. Залишки ще не проведено."),
      tableCheck,el("p","muted","Дебет мінус кредит · "+amount(result.difference)+" грн"));
    if(input.stock.length || input.debts.length || input.fixed_assets.length) review.append(el("small","",
      "Для запасів, боргів і основних засобів джерелом є рядки рахунків. З ними звірено внесені деталі."));
    if(result.errors.length) review.append(el("ul","ob-errors",...result.errors.map(text=>el("li","",text))));
    review.append(breakdown(input,refs));
    const actions=el("div","ob-nav",identified(btn("Змінити відомість",start),"edit"),btn("Змінити деталі",details));
    if(ready && data.can_post) {
      const confirm=identified(el("input"),"confirm");
      confirm.type="checkbox";
      const post=identified(btn("Провести залишки",commit,"primary"),"post");
      post.disabled=true;
      confirm.onchange=()=>{post.disabled=!confirm.checked;};
      if(ctx.office_copies) review.append(el("p","muted","ERP автоматично створює резервну копію до і після проведення. Дочекайтеся завершення."));
      review.append(el("label","ob-check",confirm,"Підтверджую звірку з документами та проведення в «"+ctx.company.name+"» на "+
        dateText(input.opening_date)+(input.open_period?" зі створенням облікового періоду.":".")));
      actions.append(post);
      async function commit() {
        if(!confirm.checked || post.disabled || !page.isConnected) return;
        post.disabled=true;
        review.inert=true;
        post.textContent=ctx.office_copies?"Копіювання та проведення…":"Проводимо…";
        try {
          const saved=await ctx.api(api+"/post","POST",{...input,token:result.token,confirm:true});
          if(saved.posted_id) {
            drafts.set(ctx,{postedId:saved.posted_id});
            if(page.isConnected) refresh();
          } else if(saved.errors?.length) {
            if(page.isConnected) check(input,{...result,errors:saved.errors,token:null});
          } else throw new Error("Не вдалося підтвердити запис.");
        } catch(err) {
          if(!page.isConnected) return;
          content.replaceChildren(message(err.message+" Перечитайте історію до повторного введення.",
            btn("Перевірити історію",refresh,"","refresh")));
        }
      }
    }
    review.append(actions);
    content.append(review);
  }
}

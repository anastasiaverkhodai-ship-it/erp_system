import {$,el,btn,tools,icon,svg,badge,loading,message,dateText,amount,allowed} from "./desk_ui.js";
import {edit} from "./desk_views.js";

const statuses={confirmed:"Підтверджено",cancelled:"Скасовано",draft:"Чернетка"};
function cents(raw) {
  if(typeof raw!=="string" || !/^\d+(\.\d{1,2})?$/.test(raw)) throw new Error("Перевірте точність сум платежів.");
  const [whole,fraction=""]=raw.split(".");
  return BigInt(whole+fraction.padEnd(2,"0"));
}
function money(n) {
  const digits=String(n<0n?-n:n).padStart(3,"0");
  return (n<0n?"−":"")+amount(digits.slice(0,-2)+"."+digits.slice(-2))+" ₴";
}
export function summarize(records,period) {
  const days=new Date(period+"-01T12:00:00Z");
  days.setUTCMonth(days.getUTCMonth()+1,0);
  const groups=Array.from({length:6},(_,i)=>({label:(5*i+1)+"–"+(i===5?days.getUTCDate():5*i+5),incoming:0n,outgoing:0n}));
  let incoming=0n,outgoing=0n;
  const rows=records.filter(r=>r.payment_date.startsWith(period+"-") && r.currency_code==="UAH");
  for(const record of rows) {
    if(record.status!=="confirmed") continue;
    const value=cents(record.amount);
    const group=groups[Math.min(5,Math.floor((Number(record.payment_date.slice(-2))-1)/5))];
    if(record.direction==="incoming") incoming+=value;
    else if(record.direction==="outgoing") outgoing+=value;
    else throw new Error("Невідомий напрям платежу.");
    group[record.direction]+=value;
  }
  return {rows,groups,incoming,outgoing};
}
function chart(groups) {
  const box=el("section","panel chart");
  const legend=el("div","legend",el("span","income","Надходження"),el("span","outcome","Виплати"));
  box.append(el("div","panel-head",el("h2","","Динаміка платежів"),legend));
  const figure=svg("svg",{viewBox:"0 0 648 195","aria-hidden":"true","class":"plot"});
  const table=el("table","sr",el("caption","","Платежі за днями місяця, грн"),
    el("thead","",el("tr","",...["Дні","Надходження","Виплати"].map(s=>el("th","",s)))));
  const body=el("tbody");
  table.append(body);
  const high=Math.max(0,...groups.flatMap(g=>[Number(g.incoming),Number(g.outgoing)]))/100;
  const unit=Math.pow(10,Math.floor(Math.log10(high||1)));
  const top=Math.ceil(high/unit*2)*unit/2;
  if(!high) {
    box.append(message("За цей місяць немає підтверджених гривневих платежів."));
    return box;
  }
  for(let i=0;i<5;i++) {
    const y=12+i*38;
    const caption=svg("text",{x:87,y:y+4,"text-anchor":"end"});
    caption.textContent=new Intl.NumberFormat("uk-UA",{notation:"compact",maximumFractionDigits:1}).format(top*(4-i)/4);
    figure.append(caption,svg("line",{x1:96,x2:642,y1:y,y2:y,"stroke-dasharray":i===4?"0":"3 4"}));
  }
  groups.forEach((g,i)=>{
    const x=140+i*90;
    const label=svg("text",{x,y:187,"text-anchor":"middle"});
    label.textContent=g.label;
    figure.append(label);
    for(const dir of ["incoming","outgoing"]) {
      const height=Number(g[dir])/100/top*152;
      const rect=svg("rect",{x:x+(dir==="incoming"?-21:2),width:19,y:164-height,height,rx:4,class:dir});
      const title=svg("title",{});
      title.textContent=g.label+" · "+(dir==="incoming"?"Надходження":"Виплати")+" · "+money(g[dir]);
      rect.append(title); figure.append(rect);
    }
    body.append(el("tr","",el("th","",g.label),el("td","",money(g.incoming)),el("td","",money(g.outgoing))));
  });
  const breakdown=el("details","breakdown",el("summary","","Суми за днями"),table);
  table.className="";
  box.append(figure,breakdown);
  return box;
}
function recent(ctx,rows,parties) {
  const panel=el("section","panel recent");
  panel.append(el("div","panel-head",el("h2","","Останні платежі"),
    el("div","actions",...["bank","cash"].filter(key=>ctx.modules.some(m=>m.key===key && m.views.some(v=>v.key==="payments")))
      .map(key=>btn(key==="bank"?"Банк":"Каса",()=>ctx.go(key,"payments"),"text","next")))));
  if(!rows.length) {
    panel.append(message("Гривневих платежів за цей місяць ще немає."));
    return panel;
  }
  const lines=el("tbody");
  const table=el("table","",el("thead","",el("tr","",...["Контрагент","Дата","Номер","Стан","Сума, грн"]
    .map(t=>el("th",t==="Сума, грн"?"num":"",t)))),lines);
  table.setAttribute("aria-label","Останні гривневі платежі за місяць");
  for(const r of rows.slice(0,6)) {
    const incoming=r.direction==="incoming";
    const dir=el("span","bubble "+(incoming?"green":"violet"),icon(incoming?"down":"up"));
    dir.append(el("span","sr",incoming?"Надходження":"Виплата"));
    lines.append(el("tr","",el("td","",el("div","party",dir,parties.get(r.counterparty_id)||"Контрагент №"+r.counterparty_id)),
      el("td","",dateText(r.payment_date)),el("td","",r.number),el("td","",badge(statuses[r.status]||"Невідомий")),
      el("td","num "+(incoming?"positive":""),(incoming?"+":"−")+amount(r.amount))));
  }
  const wrap=el("div","scroll",table);
  wrap.tabIndex=0;
  panel.append(wrap);
  return panel;
}
function quick(ctx) {
  const node=el("section","panel quick",el("h2","","Швидкі дії"));
  for(const [key,tab,label,glyph] of [
    ["sales","invoices","Рахунок покупцю","file"],["purchases","orders","Замовлення постачальнику","purchases"],
    ["bank","payments","Банківський платіж","bank"],["catalog","counterparties","Новий контрагент","users"],
    ["ledger","journal","Чернетка проводки","ledger"],["payroll","employees","Новий працівник","payroll"],
    ["stock","documents","Складський документ","stock"]]) {
    const cfg=ctx.modules.find(m=>m.key===key)?.views.find(v=>v.key===tab)?.create;
    if(!cfg || !allowed(cfg,ctx)) continue;
    const b=btn(label,()=>edit(ctx,cfg,()=>ctx.go(key,tab,"Збережено.")),"shortcut",glyph);
    b.append(icon("plus"));
    node.append(b);
    if(node.childElementCount===5) break;
  }
  if(node.childElementCount===1) {
    node.firstChild.textContent="Робочі розділи";
    ctx.modules.slice(0,4).forEach(m=>node.append(btn(m.title,()=>ctx.go(m.key),"shortcut",m.icon)));
  }
  return node;
}
function tile(title,n,glyph,cls) {
  return el("div","panel tile",el("span","bubble "+cls,icon(glyph)),el("div","",el("span","muted",title),el("strong","",money(n))));
}
export async function home(ctx) {
  const heading=el("div","heading",el("h1","","Огляд"));
  const body=el("div","overview");
  $("content").replaceChildren(heading,body);
  if(ctx.office_copies && ctx.roles.includes("admin") && allowed("companies.update",ctx)) {
    const warn=()=>{
      if(!body.isConnected) return;
      const notice=message("Перевірте резервне копіювання. Останню копію не підтверджено.",
        btn("Резервні копії",()=>ctx.go("admin","copies")));
      notice.setAttribute("role","alert");
      body.before(notice);
    };
    ctx.api("/companies/"+ctx.company_id+"/office-copies").then(s=>{
      if(s.failed || !s.count || Date.parse(s.next_at)<Date.now()-300000) warn();
    }).catch(warn);
  }
  const actions=quick(ctx);
  if(!allowed("payments.read",ctx)) {
    const modules=el("div","launch");
    for(const m of ctx.modules) {
      const link=btn(m.title,()=>ctx.go(m.key),"panel launcher",m.icon);
      link.append(el("small","muted",m.views.map(v=>v.title).join(" · ")));
      modules.append(link);
    }
    body.append(el("div","split",modules,actions));
    return;
  }
  const month=el("select"), year=el("input");
  month.id="overview-month";
  month.setAttribute("aria-label","Місяць огляду");
  year.id="overview-year";
  year.required=true;
  year.type="number";year.min=1900;year.max=9999;
  year.setAttribute("aria-label","Рік огляду");
  const names=["Січень","Лютий","Березень","Квітень","Травень","Червень","Липень","Серпень","Вересень","Жовтень","Листопад","Грудень"];
  names.forEach((s,i)=>month.add(new Option(s,String(i+1).padStart(2,"0"))));
  [year.value,month.value]=ctx.period.split("-");
  heading.append(el("div","period",icon("calendar"),month,year));
  body.append(loading());
  try {
    const base="/companies/"+ctx.company_id+"/";
    const [payments,parties]=await Promise.all([ctx.api(base+"payments"),
      allowed("counterparties.read",ctx)?ctx.api(base+"counterparties"):[]]);
    if(!body.isConnected) return;
    if([...payments,...parties].some(r=>r.company_id!==ctx.company_id)) throw new Error("Перевірте підприємство.");
    const names=new Map(parties.map(p=>[p.id,p.name]));
    function paint() {
      if(!year.checkValidity() || !/^\d{4}$/.test(year.value)) { body.replaceChildren(message("Укажіть місяць огляду.")); return; }
      const selected=year.value+"-"+month.value;
      ctx.setPeriod(selected);
      const {rows,groups,incoming,outgoing}=summarize(payments,selected);
      const cards=el("div","totals",tile("Надходження",incoming,"down","green"),
        tile("Виплати",outgoing,"up","violet"),tile("Різниця",incoming-outgoing,"swap","blue"));
      body.replaceChildren(cards,el("div","split",chart(groups),actions),recent(ctx,rows,names),
        el("p","muted","Підсумки й графік охоплюють підтверджені платежі в гривні за датою платежу. У таблиці показано всі стани."));
    }
    month.onchange=paint;
    year.oninput=paint;
    paint();
  } catch(err) {
    if(body.isConnected) body.replaceChildren(message(err.message,btn("Повторити",()=>ctx.go("home"))),actions);
  }
}

// All values, including partner-supplied names and document numbers, remain text nodes.
export const $ = id => document.getElementById(id);
export function el(tag, cls, ...children) {
  const node=document.createElement(tag);
  if(cls) node.className=cls;
  node.append(...children.filter(c=>c!==null && c!==undefined));
  return node;
}
export function svg(tag, attributes) {
  const node=document.createElementNS("http://www.w3.org/2000/svg",tag);
  for(const [key,value] of Object.entries(attributes)) node.setAttribute(key,value);
  return node;
}
const glyphs={
  home:"M3 3h7v7H3z M14 3h7v7h-7z M3 14h7v7H3z M14 14h7v7h-7z",
  close:"M6 6l12 12M6 18L18 6", menu:"M3 5h18M3 12h18M3 19h18",
  exit:"M9 4H4v16h5m-1-8h13l-5-5m5 5-5 5", refresh:"M20 5v6h-6 M4 19v-6h6 M20 11a8 8 0 0 0-15-3m-1 5a8 8 0 0 0 15 3",
  search:"M16 16l5 5M18 10.5a7.5 7.5 0 1 1-15 0 7.5 7.5 0 1 1 15 0",
  book:"M12 6Q7 3 2 5v14q5-2 10 1 5-3 10-1V5q-5-2-10 1zM12 6v14",
  sales:"M3 19V5M3 19h18M6 14l5-5 4 3 6-7m0 5V5h-5",
  purchases:"M2 4h3l3 12h11l3-9H6M10 20a1 1 0 1 1-2 0 1 1 0 1 1 2 0m9 0a1 1 0 1 1-2 0 1 1 0 1 1 2 0",
  stock:"M3 7l9-5 9 5v10l-9 5-9-5zM3 7l9 5 9-5M12 12v10M7.5 4.5l9 5",
  cash:"M4 5h16q2 0 2 2v10q0 2-2 2H4q-2 0-2-2V7q0-2 2-2z M15 12a3 3 0 1 1-6 0 3 3 0 1 1 6 0M5 12h.2M19 12h.2",
  bank:"M2 9l10-6 10 6zM5 12v6M12 12v6M19 12v6M2 21h20",
  ledger:"M5 3h14v18H5zM9 3v18M12 8h4m-4 4h4", vat:"M5 19 19 5M10 7a3 3 0 1 1-6 0 3 3 0 1 1 6 0m10 10a3 3 0 1 1-6 0 3 3 0 1 1 6 0",
  users:"M15 20v-1a6 5 0 0 0-12 0v1M13 7a4 4 0 1 1-8 0 4 4 0 1 1 8 0M17 4q6 3 0 7m0 4q5 1 4 5",
  assets:"M3 20h18M5 20V4h10v16M15 10h5v10M8 8h3m-3 4h3m-3 4h3",
  budget:"M10 3a9 9 0 1 0 11 11H10zM14 2v8h8a9 9 0 0 0-8-8z",
  reports:"M3 20V4m0 16h18M8 16v-6m5 6V5m5 11V8",
  wallet:"M20 9V7H5a2 2 0 0 1-2-2q0-2 2-2h12v4M3 5v13q0 2 2 2h15v-4m1-5h-5a2 2 0 0 0 0 4h5z",
  calendar:"M4 5h16v16H4zM4 10h16M8 3v4m8-4v4",
  file:"M5 3h9l5 5v13H5zM14 3v6h5M9 13h6m-6 4h4",
  shield:"M12 2 4 5v6q0 7 8 11 8-4 8-11V5zM8 12l3 3 5-6", arrow:"M3 12h17m-6-6 6 6-6 6",
  settings:"M3 7h3m5 0h10M3 17h10m5 0h3M11 7a2.5 2.5 0 1 1-5 0 2.5 2.5 0 1 1 5 0m7 10a2.5 2.5 0 1 1-5 0 2.5 2.5 0 1 1 5 0",
  plus:"M12 4v16M4 12h16", up:"M6 18 18 6M6 6h12v12", down:"M18 6 6 18M6 6v12h12",
  swap:"M3 8h18l-5-5M21 16H3l5 5", next:"m9 6 6 6-6 6", prev:"m15 6-6 6 6 6"
};
Object.assign(glyphs,{building:glyphs.assets,payroll:glyphs.users,chart:glyphs.reports});
export function icon(name) {
  const node=svg("svg",{width:19,height:19,viewBox:"0 0 24 24",fill:"none",stroke:"currentColor",
    "stroke-width":1.8,"stroke-linecap":"round","stroke-linejoin":"round","aria-hidden":true});
  node.append(svg("path",{d:glyphs[name]||glyphs.file}));
  return node;
}
export function btn(label, action, cls="", glyph="") {
  const node=el("button",cls,glyph?icon(glyph):null,label);
  node.type="button";
  if(action) node.addEventListener("click",action);
  return node;
}
export function tools(label, action, glyph) {
  const b=btn("",action,"icon",glyph);
  b.title=label;
  b.setAttribute("aria-label",label);
  return b;
}
export function close() {
  const dialog=$("dialog");
  dialog.close();
  dialog.replaceChildren();
  dialog.oncancel=null;
}
export function modal(title,cls="") {
  const dialog=$("dialog");
  close();
  dialog.className=cls;
  const heading=el("h2","",title);
  heading.id="modal-heading";
  const body=el("div","body");
  dialog.replaceChildren(el("div","modal-head", heading, tools("Закрити",close,"close")),body);
  dialog.oncancel=e=>{e.preventDefault();close();};
  dialog.showModal();
  return body;
}
export const message=(text,action=null)=>el("div","message",el("strong","",text),action);
export function loading() {
  const node=el("div","loading","Завантаження…");
  node.setAttribute("role","status");
  return node;
}
export const today=()=>new Intl.DateTimeFormat("sv-SE",{timeZone:"Europe/Kyiv"}).format(new Date());
export function dateText(s,withTime=false) {
  if(!s) return "—";
  const d=new Date(withTime?s:String(s).slice(0,10)+"T12:00:00Z");
  return isNaN(d) ? "—" : d.toLocaleString("uk-UA",{year:"numeric",month:"2-digit",day:"2-digit",timeZone:"Europe/Kyiv",...(withTime?{hour:"2-digit",minute:"2-digit"}:{})});
}
export function amount(v) {
  if(v==null || v==="") return "—";
  // Intl accepts decimal strings without converting large monetary values to doubles.
  return new Intl.NumberFormat("uk-UA",{minimumFractionDigits:2,maximumFractionDigits:2}).format(String(v));
}
export function badge(s) {
  const cls=/^(Підтверджено|Проведено|Активн|Виконано|Закрито|Так$)/i.test(s)?"good":
    /^(Скасовано|Відхилено|Ні$)/.test(s)?"bad":/^(Чернетка|Очікує|Частково)/.test(s)?"wait":"";
  return el("span","badge "+cls,s);
}
export function allowed(rule,ctx) {
  if(!rule) return true;
  if(typeof rule==="string") return ctx.permissions.includes(rule);
  if(Array.isArray(rule)) return rule.every(p=>allowed(p,ctx));
  return allowed(rule.permission,ctx) && (!rule.any || rule.any.some(p=>allowed(p,ctx)));
}
export function rowsOf(data,cfg,ctx) {
  const rows=cfg.rows ? cfg.rows(data,ctx) : Array.isArray(data)?data:Array.isArray(data?.items)?data.items:[data];
  if(!Array.isArray(rows)) throw new Error("Не вдалося прочитати записи.");
  return rows;
}

(() => {
  "use strict";
  const $ = id => document.getElementById(id);
  const show = (id, on) => { $(id).hidden = !on; };
  const display = (id, text) => { $(id).textContent = text; };
  const value = id => $(id).value.trim();
  const day = iso => iso ? iso.split("-").reverse().join(".") : "—";
  const prefix = () => "/companies/" + companyId + "/reports";
  let token = "", companyId, controller, catalog, report;
  class Problem extends Error {}
  function check(condition, message = "Перевірте дані підприємства й повторіть запит.") {
    if (!condition) throw new Problem(message);
  }
  function note(message = "", error = false) {
    display("notice", message);
    $("notice").classList.toggle("error", error);
    if (error) $("notice").scrollIntoView({block:"nearest"});
  }
  function element(tag, text, cls) {
    const node = document.createElement(tag);
    if (text != null) node.textContent = text;
    if (cls) node.className = cls;
    return node;
  }
  function button(text, fn, cls) {
    const b = element("button",text,cls);
    b.type = "button";
    b.onclick = fn;
    return b;
  }
  function options(id, choices) {
    $(id).replaceChildren(...choices.map(([key,label]) => new Option(label, key)));
  }
  function logout() {
    controller?.abort();
    controller = null;
    token = "";
    $("company").replaceChildren();
    clearCompany();
    $("login").reset();
    $("workspace").inert = $("login").inert = false;
    show("login",true);
    show("workspace",false);
    show("logout",false);
    note();
  }
  async function run(task) {
    if (controller) return;
    const turn = controller = new AbortController();
    $("workspace").inert = $("login").inert = true;
    note("Обробляємо запит…");
    try {
      const result = await task();
      if (controller === turn) note(result);
    } catch (error) {
      if (controller === turn) note(error instanceof Problem ? error.message :
        "Відповідь не отримано. Перевірте з’єднання й повторіть запит.", true);
    } finally {
      if (controller === turn) {
        controller = null;
        $("workspace").inert = $("login").inert = false;
      }
    }
  }
  async function api(path, body, download = false) {
    const {signal} = controller;
    const response = await fetch("/api/v1" + path, {
      method:body ? "POST" : "GET", signal, cache:"no-store", credentials:"omit",
      redirect:"error", referrerPolicy:"no-referrer",
      headers:{...(token ? {Authorization:"Bearer " + token} : {}),
               ...(body ? {"Content-Type":"application/json"} : {})},
      body:body ? JSON.stringify(body) : undefined
    });
    if (signal.aborted) throw new Problem();
    if (response.status === 401 && token) {
      logout();
      note("Сеанс закінчився. Увійдіть знову.", true);
      throw new Problem();
    }
    if (response.status === 403 && token) {
      clearCompany();
      $("company").value = "";
      throw new Problem("Бракує прав. Перевірте доступ або виберіть інше підприємство.");
    }
    if (!response.ok && path === "/auth/login") throw new Problem("Перевірте пошту та пароль.");
    if (response.ok && download) return response;
    const data = await response.json().catch(() => null);
    if (signal.aborted) throw new Problem();
    if ([400,404,409,413,422,503].includes(response.status))
      throw new Problem(typeof data?.detail === "string" ? data.detail : "Звірте реквізити й оновіть дані.");
    check(response.ok && data);
    return data;
  }

  $("login").onsubmit = event => {
    event.preventDefault();
    run(async () => {
      const {email, password} = $("login").elements;
      const body = {email:email.value.trim(),password:password.value};
      password.value = "";
      token = "";
      const result = await api("/auth/login", body);
      check(typeof result.access_token === "string" && result.access_token, "Не вдалося відкрити сеанс.");
      token = result.access_token;
      const companies = await api("/companies/");
      $("login").reset();
      options("company", [["", companies.length ? "Оберіть підприємство" : "Немає доступних підприємств"],
        ...companies.map(c => [c.id, c.name + (c.edrpou ? " · " + c.edrpou : "")])]);
      show("login", false);
      show("workspace", true);
      show("logout", true);
      if (companies.length === 1) $("company").value = companies[0].id;
      await switchCompany();
    });
  };
  $("logout").onclick = logout;
  window.addEventListener("pagehide", logout);
  $("company").onchange = () => run(switchCompany);

  const groupLabels = [
    ["Розрахунки", ["cash","statement","aging"]],
    ["Продажі та запаси", ["sales","stock","movements"]],
    ["Облік", ["trial","ledger","vat","management"]]
  ];
  const marks = {
    cash:"M3 5h16v14H3z M19 10h-6v4h6 M16 12h.2",
    statement:"M6 3H18V21L15 19L12 21L9 19L6 21Z M9 8h6 M9 12h6 M9 16h3",
    aging:"M12 3a9 9 0 1 1 0 18a9 9 0 1 1 0-18 M12 7v5l3 2",
    sales:"M4 20h16 M6 16v-3 M12 16V9 M18 16V6 M4 8l6-4 3 2 6-4",
    stock:"M3 7l9-4 9 4v10l-9 4-9-4Z M3 7l9 4 9-4 M12 11v10 M8 5l9 4",
    movements:"M3 8h17l-4-4 M21 16H4l4 4",
    trial:"M3 4H21V20H3Z M3 9H21 M3 14.5H21 M10 9V20 M15.5 9V20",
    ledger:"M5 6q0-2 2-2H19V20H7q-2 0-2-2z M5 18q0-2 2-2h12 M9 8h6 M9 12h4",
    vat:"M6 3H18V21H6Z M9 15l6-6 M10 8a1 1 0 1 1 0 2a1 1 0 1 1 0-2 M14 14a1 1 0 1 1 0 2a1 1 0 1 1 0-2",
    management:"M3 4h8v8H3Z M15 4h6v4h-6Z M3 16h8v4H3Z M15 12h6v8h-6Z"
  };
  const filterLabels = {
    counterparty_id:["Контрагент","Усі контрагенти","counterparties"],
    product_id:["Товар","Усі товари","products"],
    warehouse_id:["Склад","Усі склади","warehouses"],
    account_id:["Рахунок обліку","Усі рахунки","accounts"],
    side:["Сторона","Покупці та постачальники"]
  };
  const svg = (tag, attrs, text) => {
    const node = document.createElementNS("http://www.w3.org/2000/svg",tag);
    for (const [k,v] of Object.entries(attrs)) node.setAttribute(k,v);
    if (text != null) node.textContent = text;
    return node;
  };
  let chosen, criteria, rows, series, focusKey, page, lastDownload;
  function closeDetails() {
    if ($("details").open) $("details").close();
    display("source","");
  }
  $("close").onclick = closeDetails;
  $("details").onclose = () => display("source","");
  function resetResult() {
    closeDetails();
    report = criteria = rows = series = focusKey = null;
    page = 0;
    for (const id of ["title","periodLabel","applied","metrics","warnings","plot","focusDay","scroller","count"])
      display(id,"");
    $("search").value = "";
    $("result").inert = false;
    show("result",false);
    show("selection",false);
  }
  function clearCompany() {
    if (lastDownload) URL.revokeObjectURL(lastDownload);
    lastDownload = null;
    catalog = chosen = companyId = null;
    resetResult();
    show("layout",false);
    show("access",false);
    for (const id of ["access","report","categories","optional","definition"]) display(id,"");
    $("report").disabled = true;
    for (const id of ["start","end"]) $(id).max = $(id).value = "";
    $("period").value = "month";
  }
  async function switchCompany() {
    clearCompany();
    if (!value("company")) return;
    companyId = Number(value("company"));
    let data;
    try {
      data = await api(prefix() + "/catalog");
    } catch (error) {
      if (companyId) $("company").value = "";
      throw error;
    }
    check(data.company_id === companyId && companyId === Number(value("company")));
    catalog = data;
    if (!catalog.reports.length) {
      display("access","Немає доступних звітів. Перевірте права для цього підприємства.");
      show("access",true);
      return;
    }
    const items = [];
    for (const [label,keys] of groupLabels) {
      const group = keys.map(k=>data.reports.find(r=>r.kind===k)).filter(Boolean);
      if (!group.length) continue;
      $("categories").append(element("strong",label));
      for (const item of group) {
        const tab = button(item.title,()=>run(()=>selectReport(item.kind)));
        const icon = svg("svg",{viewBox:"0 0 24 24", fill:"none", stroke:"currentColor",
          "stroke-width":1.8,"stroke-linecap":"round","stroke-linejoin":"round","aria-hidden":true});
        icon.append(svg("path",{d:marks[item.kind]}));
        tab.prepend(icon);
        tab.dataset.kind = item.kind;
        $("categories").append(tab);
        items.push([item.kind,item.title]);
      }
    }
    check(items.length);
    options("report",items);
    $("report").disabled = false;
    $("start").max = $("end").max = data.today;
    $("start").value = data.start;
    $("end").value = data.today;
    $("period").value = data.start === data.today.slice(0,7) + "-01" ? "month" : "custom";
    show("layout",true);
    await selectReport(items[0][0]);
  }
  $("report").onchange = () => run(()=>selectReport(value("report")));
  async function selectReport(kind, accountId) {
    chosen = catalog.reports.find(r=>r.kind===kind);
    check(chosen);
    resetResult();
    $("report").value = kind;
    for (const tab of $("categories").querySelectorAll("button"))
      tab.setAttribute("aria-pressed",tab.dataset.kind === kind);
    display("definition",chosen.description);
    display("endLabel",kind === "aging" ? "Станом на" : "До");
    $("optional").replaceChildren();
    for (const key of chosen.filters) {
      const [name,empty,field] = filterLabels[key];
      const label = element("label",name);
      const select = element("select");
      select.id = key;
      label.append(select);
      $("optional").append(label);
      const choices = field ? catalog[field].filter(c=>kind !== "cash" || /^(30|31)/.test(c.code))
        .map(c=>[c.id,c.name]) : [["customer","Покупці"],["supplier","Постачальники"]];
      options(key,[["",empty],...choices]);
    }
    if (accountId) {
      $("account_id").value = accountId;
      check(value("account_id") === accountId, "Перевірте доступ до рахунку.");
    }
    if ($("filters").reportValidity()) await refresh();
  }
  function requestData() {
    const data = {kind:chosen.kind,start:value("start"),end:value("end")};
    for (const key of chosen.filters) {
      const input = value(key);
      if (input) data[key] = key === "side" ? input : Number(input);
    }
    return data;
  }
  function current() {
    return report && report.company_id === Number(value("company")) && value("report") === chosen.kind &&
      JSON.stringify(requestData()) === JSON.stringify(criteria);
  }
  function markSelection() {
    show("clearFilters",chosen.filters.some(key=>value(key)));
    const dirty = report && !current();
    $("result").inert = Boolean(dirty);
    show("selection",dirty);
  }
  $("optional").onchange = markSelection;
  for (const id of ["start","end"]) $(id).oninput = () => {
    $("period").value = "custom";
    markSelection();
  };
  $("period").onchange = () => {
    const key = value("period");
    if (key === "custom") return;
    const [year, month] = catalog.today.split("-").map(Number);
    const start = {month:month-1,previous:month-2,year:0,quarter:3*Math.floor((month-1)/3)}[key];
    const ymd = (m,d) => new Date(Date.UTC(year,m,d)).toISOString().slice(0,10);
    $("start").value = ymd(start,1);
    $("end").value = key === "previous" ? ymd(month-1,0) : catalog.today;
    markSelection();
  };
  $("clearFilters").onclick = () => {
    for (const key of chosen.filters) $(key).value = "";
    markSelection();
  };
  $("filters").onsubmit = event => {
    event.preventDefault();
    run(refresh);
  };
  async function refresh() {
    resetResult();
    markSelection();
    const data = requestData();
    const span = (Date.parse(data.end) - Date.parse(data.start)) / 86400000;
    check(span >= 0 && span <= 365 && data.end <= catalog.today,
      "Виберіть період до 366 днів включно. Дата завершення має бути не пізніше сьогодні.");
    const result = await api(prefix() + "/query",data);
    check(result.company_id === companyId && Number(value("company")) === companyId &&
      result.kind === data.kind && result.start === data.start && result.end === data.end &&
      /^[a-f0-9]{64}$/.test(result.hash));
    criteria = data;
    report = result;
    render();
  }

  const formats = {
    xlsx:"application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    pdf:"application/pdf", csv:"text/csv"
  };
  for (const ex of $("exports").querySelectorAll("button")) ex.onclick = () => run(async () => {
    check(current(),"Сформуйте звіт за новими умовами.");
    const format = ex.dataset.export;
    check(Object.hasOwn(formats,format));
    const {signal} = controller;
    let response;
    try {
      response = await api(prefix() + "/export/" + format,{...criteria, hash:report.hash},true);
    } catch (error) {
      if (!signal.aborted) resetResult();
      throw error;
    }
    check(response.headers.get("content-type")?.split(";")[0] === formats[format],
      "Не вдалося перевірити формат файлу.");
    const blob = await response.blob();
    check(!signal.aborted && current() && blob.size > 0);
    const url = URL.createObjectURL(blob);
    const a = element("a");
    a.href = lastDownload = url;
    a.download = "ERP-" + companyId + "-" + chosen.kind + "-" + report.start + "-" + report.end + "." + format;
    document.body.append(a);
    a.click();
    a.remove();
    setTimeout(()=>URL.revokeObjectURL(url),30000);
    return "Файл " + ex.textContent + " підготовлено для завантаження.";
  });

  // Preserve the server's exact decimals, including quantity and percentage scales.
  function decimal(raw) {
    if (raw == null) return "—";
    const text = String(raw);
    if (!/^-?\d+(\.\d+)?$/.test(text)) return text;
    const [whole,fraction] = text.split(".");
    return whole.replace(/\B(?=(\d{3})+(?!\d))/g,"\u00a0") + (fraction ? "," + fraction : "");
  }
  function formatted(row,column) {
    const raw = row.values[column.key];
    if (raw == null) return "—";
    if (column.type === "date") return day(raw);
    if (column.type === "text") return raw;
    return decimal(raw);
  }
  function render() {
    display("title",report.title);
    display("periodLabel",report.company_name + " · " + (report.kind === "aging" ?
      "станом на " + day(report.end) : day(report.start) + " – " + day(report.end)));
    show("applied",report.filters.length);
    display("applied",report.filters.join(" · "));
    for (const warning of report.warnings) $("warnings").append(element("li",warning));
    report.metrics.forEach(({label,value,unit},index) => {
      const tile = element("div",null,"metric");
      if (report.kind === "cash" && index === report.metrics.length-1) tile.classList.add("primary");
      const amount = decimal(value);
      const strong = element("strong",amount,amount.length > 12 ? "smaller" : "");
      if (unit && value != null) strong.append(element("em"," " + unit));
      tile.append(element("span",label),strong);
      $("metrics").append(tile);
    });
    if (report.kind === "cash") series = flows(report.rows);
    show("activity",series?.length);
    show("result",true);
    if (series?.length) {
      plot();
      describeFocus();
    }
    filterRows();
  }
  function details(row) {
    const list = pairs => {
      const dl = element("dl");
      for (const [label,text] of pairs) {
        const pair = element("div");
        pair.append(element("dt",label),element("dd",text ?? "—"));
        dl.append(pair);
      }
      return dl;
    };
    $("source").replaceChildren(element("h3",report.title),
      list(report.columns.map(c=>[c.label,formatted(row,c)])));
    const sources = Object.entries(row.details);
    if (sources.length) $("source").append(element("h3","Джерела та розрахунок"),list(sources));
    const accountId = row.details["ID рахунку"];
    if (current() && chosen.kind === "trial" && catalog.reports.some(r=>r.kind === "ledger") &&
        catalog.accounts.some(a=>String(a.id) === accountId)) {
      $("source").append(button("Відкрити журнал за рахунком",()=>{
        closeDetails();
        run(()=>selectReport("ledger",accountId));
        $("filters").scrollIntoView({block:"start"});
      },"primary"));
    }
    $("details").showModal();
    $("details").scrollTop = 0;
  }
  const pageSize = 20;
  const normalize = text => String(text).toLocaleLowerCase("uk").replace(/\s/g,"");
  function filterRows() {
    const needle = normalize(value("search"));
    rows = report.rows.filter(row => {
      if (focusKey && !row.values.date.startsWith(focusKey)) return false;
      if (!needle) return true;
      return [...Object.values(row.values),...Object.values(row.details),
        ...report.columns.map(c=>formatted(row,c))].some(v=>v != null && normalize(v).includes(needle));
    });
    page = 0;
    table();
  }
  $("search").oninput = filterRows;
  $("previous").onclick = () => { page--; table(); };
  $("next").onclick = () => { page++; table(); };
  function table() {
    const start = page * pageSize, end = Math.min(rows.length,start+pageSize);
    const container = $("scroller");
    container.replaceChildren();
    show("turn",rows.length > pageSize);
    $("previous").disabled = page === 0;
    $("next").disabled = end === rows.length;
    display("count", (rows.length ? (start+1) + "–" + end : "0") + " з " + rows.length +
      (rows.length !== report.rows.length ? " · У звіті " + report.rows.length : ""));
    if (!rows.length) {
      container.append(element("p",report.rows.length ? "Збігів немає. Змініть умови пошуку."
        : "За вибраний період і умовами немає записів.","empty"));
      return;
    }
    const grid = element("table");
    grid.setAttribute("aria-label",report.title);
    const head = grid.createTHead().insertRow(), body = grid.createTBody();
    const cls = col => ["money","qty","percent"].includes(col.type) ? "numeric" : col.type;
    for (const col of report.columns) head.append(element("th",col.label,cls(col)));
    head.append(element("th","Перегляд"));
    for (const row of rows.slice(start,end)) {
      const line = body.insertRow();
      for (const col of report.columns) {
        const field = element("td",formatted(row,col),cls(col));
        if (cls(col) === "numeric" && String(row.values[col.key]).startsWith("-"))
          field.classList.add("negative");
        field.dataset.label = col.label;
        line.append(field);
      }
      line.insertCell().append(button("Деталі",()=>details(row)));
    }
    container.append(grid);
    container.scrollTop = 0;
  }

  // Group only the two cash-flow columns. Transfers are internal. Use integer kopiykas.
  const kopecks = n => BigInt(n.replace(".",""));
  function money(n) {
    const digits = (n < 0n ? -n : n).toString().padStart(3,"0");
    return decimal((n < 0n ? "-" : "") + digits.slice(0,-2) + "." + digits.slice(-2));
  }
  function flows(items) {
    const monthly = new Set(items.map(item=>item.values.date)).size > 31;
    const totals = new Map();
    for (const {values:{date,incoming,outgoing}} of items) {
      if (!date || ![incoming,outgoing].every(s=>/^-?\d+\.\d{2}$/.test(s))) return [];
      const key = monthly ? date.slice(0,7) : date;
      if (!totals.has(key)) totals.set(key,{key,incoming:0n,outgoing:0n});
      const total = totals.get(key);
      total.incoming += kopecks(incoming);
      total.outgoing += kopecks(outgoing);
    }
    return [...totals.values()].sort((a,b)=>a.key.localeCompare(b.key));
  }
  function describePoint(entry) {
    return day(entry.key) + " · Надійшло " + money(entry.incoming) + " грн · Вибуло " +
      money(entry.outgoing) + " грн";
  }
  function describeFocus() {
    const focus = series.find(e=>e.key === focusKey);
    if (!focus) {
      display("focusDay","Виберіть стовпчик, щоб переглянути операції за цей період.");
      return;
    }
    $("focusDay").replaceChildren(element("span",describePoint(focus)),
      button("Весь період",()=>selectPoint(null)));
  }
  function selectPoint(key) {
    focusKey = key === focusKey ? null : key;
    for (const g of $("plot").querySelectorAll("[data-i]"))
      g.setAttribute("aria-pressed",series[g.dataset.i].key === focusKey);
    describeFocus();
    filterRows();
  }
  function plot() {
    const host = $("plot");
    const values = series.flatMap(e=>[e.incoming,e.outgoing]);
    const max = values.reduce((a,b)=>a>b?a:b,0n);
    const min = values.reduce((a,b)=>a<b?a:b,0n);
    const range = max - min;
    if (!range) {
      show("activity",false);
      return;
    }
    const label = v => money(v).replace(/,00$/,"");
    const pad = 17 + 8*Math.max(label(max).length,label(min).length);
    const monthly = series[0].key.length === 7;
    display("movementTitle",monthly ? "За місяцями, грн" : "За днями, грн");
    const width = Math.max(host.clientWidth,pad + (monthly ? 60 : 32)*series.length + 10);
    const chart = svg("svg",{width,height:220,role:"group","aria-labelledby":"movementTitle"});
    const step = (width-pad-10)/series.length;
    const bar = Math.min(step*.32,32);
    // Convert to pixel units only after aggregating and scaling in integers.
    const y = n => 17 + Number((max-n)*16400n/range)/100;
    const ticks = new Set([max,0n,min]);
    if (max*2n > range) ticks.add(max/2n);
    if (-min*2n > range) ticks.add(min/2n);
    for (const v of ticks) {
      if (v && Math.abs(y(v)-y(0n)) < 16) continue;
      chart.append(svg("text",{x:pad-10,y:y(v)+4,"text-anchor":"end"},label(v)),
        svg("line",{x1:pad,x2:width-8,y1:y(v),y2:y(v),stroke:v?"#e1e9e6":"#94a9a4"}));
    }
    series.forEach((point,i)=>{
      const x = pad + (i+.5)*step, caption = describePoint(point);
      const group = svg("g",{"data-i":i,role:"button",tabindex:0,"aria-label":caption,
        "aria-pressed":point.key===focusKey});
      group.append(svg("title",{},caption),svg("rect",{x:x-step/2+1,y:4,width:step-2,height:210,rx:5,class:"shade"}));
      for (const [n,pos,fill] of [[point.incoming,x-bar-1,"#0d836c"],[point.outgoing,x+1,"#c97935"]]) {
        if (n) group.append(svg("rect",{x:pos,y:Math.min(y(n),y(0n)),width:bar,
          height:Math.abs(y(n)-y(0n)),rx:3,fill}));
      }
      const date = day(point.key);
      if (monthly || step > 43 || i%2 === 0)
        group.append(svg("text",{x,y:204,"text-anchor":"middle"},point.key.length===7 ? date : date.slice(0,5)));
      group.onclick = () => selectPoint(point.key);
      group.onkeydown = event => {
        if (event.key === " " || event.key === "Enter") {
          event.preventDefault();
          selectPoint(point.key);
        }
      };
      chart.append(group);
    });
    host.replaceChildren(chart);
  }
  new ResizeObserver(() => {
    if (series?.length && !$("activity").hidden && $("plot").clientWidth) plot();
  }).observe($("plot"));
})();

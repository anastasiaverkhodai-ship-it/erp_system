(() => {
  "use strict";
  const $ = id => document.getElementById(id);
  const show = (id, on) => { $(id).hidden = !on; };
  const display = (id, text) => { $(id).textContent = text; };
  const value = id => $(id).value.trim();
  const day = iso => iso ? iso.split("-").reverse().join(".") : "—";
  function decimal(raw) {
    if (raw == null) return "—";
    const [main, fraction] = String(raw).split(".");
    return main.replace(/\B(?=(\d{3})+(?!\d))/g, " ") + (fraction ? "," + fraction : "");
  }
  function cents(n) {
    const [main,fraction = ""] = String(n).split(".");
    return BigInt(main + fraction.padEnd(2,"0"));
  }
  const uah = n => decimal(n) + " грн";
  const sections = Array.from(document.querySelectorAll("nav button"));
  const prefix = () => "/companies/" + companyId + "/fx";
  let token = "", companyId, state, controller, decision, related, tab = "overview", dirty = false;
  const kinds = {
    receivable:"Заборгованість покупця", payable:"Заборгованість перед постачальником",
    settle:"Погашення боргу", buy:"Купівля валюти", sell:"Продаж валюти",
    revalue:"Переоцінка", opening:"Початковий залишок", match:"Звірка з випискою", reverse:"Сторно"
  };
  const labels = {
    bank:"На рахунках", receivable:"Нам винні", payable:"Ми винні",
    realized:"Реалізовані курсові різниці", unrealized:"Нереалізовані курсові різниці",
    spread:"Результат купівлі та продажу"
  };
  const codes = ["USD","EUR"];
  const banking = ["buy","sell","settle","match"];
  const results = ["realized","unrealized","spread"];
  const balances = ["bank","receivable","payable"];
  // Retain idempotency keys only in memory until a write succeeds or the user signs out.
  const retries = new Map();
  class Problem extends Error {}
  function check(condition, message = "Оновіть дані підприємства й повторіть дію.") {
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
  function status(text, cls = "") {
    return element("span",text,"tag " + cls);
  }
  function pair(main, extra) {
    const box = element("div");
    box.append(element("strong",main));
    if (extra) box.append(element("small",extra));
    return box;
  }
  function table(id, title, labels, rows, empty) {
    const container = $(id);
    if (!rows.length) {
      container.replaceChildren(element("p", empty, "empty"));
      return;
    }
    const t = element("table");
    t.setAttribute("aria-label", title);
    const head = t.createTHead().insertRow();
    for (const label of labels) {
      const col = element("th",label);
      col.scope = "col";
      head.append(col);
    }
    const body = t.createTBody();
    for (const row of rows) {
      const tr = body.insertRow();
      row.forEach((v,i) => {
        const cell = tr.insertCell();
        cell.dataset.label = labels[i];
        if (v instanceof Node) {
          if (v.classList.contains("btns")) cell.className = "actionCell";
          cell.append(v);
        } else {
          cell.textContent = v ?? "—";
          if (String(v).startsWith("-")) cell.className = "negative";
        }
      });
    }
    container.replaceChildren(t);
    container.scrollTop = 0;
  }
  function amount(id) {
    const raw = value(id).replace(",",".");
    check(/^\d+(?:[.]\d{1,2})?$/.test(raw), "Укажіть суму з точністю до двох знаків після коми.");
    check(raw.split(".")[0].length<=16,"До коми вкажіть не більше 16 цифр.");
    check(cents(raw) > 0n, "Сума має бути більшою за нуль.");
    const [whole, fraction = ""] = raw.split(".");
    return whole.replace(/^0+(?=\d)/, "") + "." + fraction.padEnd(2,"0");
  }
  function choose(section) {
    tab = section;
    for (const item of sections) {
      const on = section === item.dataset.section;
      show(item.dataset.section,on);
      item.setAttribute("aria-pressed",on);
    }
    note();
  }
  for (const item of sections) item.onclick = () => choose(item.dataset.section);
  function closeDecision() {
    decision = null;
    if ($("decision").open) $("decision").close();
    $("decisionForm").reset();
    display("decisionTitle","");
    for (const id of ["decisionInfo","previewInfo","lines"]) display(id,"");
  }

  function resetQuote() {
    show("rateResult",false);
    display("rateResult","");
  }
  function clearDraft() {
    dirty = false;
    related = null;
    closeDecision();
    $("operation").reset();
    $("currency").disabled = $("kind").disabled = $("opDay").disabled = false;
    options("currency",codeOptions);
    display("new","Нова операція");
    for (const id of ["kind","bank","uahBank","debt","partner","account","instructions",
                      "entryTitle","amountLabel","statement","statementHelp"]) display(id,"");
  }
  function clearCompany() {
    state = companyId = null;
    retries.clear();
    clearDraft();
    show("companyArea",false);
    $("companyArea").inert = false;
    show("selection",false);
    $("lookup").reset();
    $("year").open = false;
    resetQuote();
    for (const id of ["metrics","warnings","totals","today","comparison","debtCount","debts","banks",
                      "eventCount","operations","yearRows","yearTitle","openings"]) display(id,"");
    for (const id of ["eventKind","eventCurrency","debtKind"]) $(id).selectedIndex = 0;
    for (const id of ["refresh","todayButton"]) $(id).disabled = !value("company");
    for (const id of ["asOf","opDay","quoteDay"]) $(id).max = $(id).value = "";
    $("asOf").disabled = true;
  }
  const discard = () => !dirty || window.confirm("Скасувати незбережену операцію?");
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
        "Відповідь не отримано. Перевірте список операцій або повторіть запит.", true);
    } finally {
      if (controller === turn) {
        controller = null;
        $("workspace").inert = $("login").inert = false;
      }
    }
  }
  async function api(path, body) {
    const {signal} = controller;
    const response = await fetch("/api/v1" + path, {
      method:body ? "POST" : "GET", signal, cache:"no-store", credentials:"omit",
      redirect:"error", referrerPolicy:"no-referrer",
      headers:{...(token ? {Authorization:"Bearer " + token} : {}),
               ...(body ? {"Content-Type":"application/json"} : {})},
      body:body ? JSON.stringify(body) : undefined
    });
    const data = await response.json().catch(() => null);
    if (signal.aborted) throw new Problem();
    if (response.status === 401 && token) {
      logout();
      note("Сеанс закінчився. Увійдіть знову.", true);
      throw new Problem();
    }
    if (response.status === 403 && token) {
      clearCompany();
      throw new Problem("Бракує прав. Перевірте доступ або виберіть інше підприємство.");
    }
    if (!response.ok && path === "/auth/login") throw new Problem("Перевірте пошту та пароль.");
    if ([409,422,502,503,504].includes(response.status))
      throw new Problem(typeof data?.detail === "string" ? data.detail : "Звірте реквізити й оновіть дані.");
    check(response.ok && data);
    return data;
  }

  async function refresh(asOf = "") {
    const data = await api(prefix() + (asOf ? "/report" : "/status"),asOf ? {day:asOf} : undefined);
    check(data.company_id === companyId && companyId === Number(value("company")));
    check(!asOf || data.day === asOf);
    state = data;
    render();
  }
  async function switchCompany() {
    clearCompany();
    if (!value("company")) return;
    companyId = Number(value("company"));
    choose("overview");
    await refresh();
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
      $("company").replaceChildren(new Option(companies.length ? "Оберіть підприємство" :
        "Немає доступних підприємств",""));
      for (const c of companies) $("company").add(new Option(c.name + (c.edrpou ? " · " + c.edrpou : ""), c.id));
      show("login", false);
      show("workspace", true);
      show("logout", true);
      if (companies.length === 1) $("company").value = companies[0].id;
      await switchCompany();
    });
  };
  $("logout").onclick = () => { if (discard()) logout(); };
  window.addEventListener("pagehide", logout);
  window.addEventListener("beforeunload", e => {
    if (dirty) { e.preventDefault(); e.returnValue = true; }
  });
  $("company").onchange = () => {
    if (discard()) run(switchCompany);
    else $("company").value = companyId;
  };
  function pendingDate() {
    const changed = !!state && state.day !== value("asOf");
    $("companyArea").inert = changed;
    show("selection",changed);
  }
  $("asOf").oninput = pendingDate;
  function reload(today = false) {
    if (!state) return run(switchCompany);
    const asOf = today ? "" : value("asOf");
    // Only editable facts survive a report refresh in this company. Rebuild all
    // options and permissions from the new snapshot and require another preview.
    const activeTab = tab;
    const draft = dirty || related ? {
      eventId:related?.id, lineId:related?.line_id, kind:value("kind"), code:value("currency"),
      fields:Object.fromEntries(["opDay","reference","debt","partner","account","bank","uahBank","amount","actual","statement"]
        .filter(id=>!$(id).disabled).map(id=>[id,value(id)]))
    } : null;
    run(async () => {
      await refresh(asOf);
      clearDraft();
      if (activeTab==="entry") choose("overview");
      if (!draft) return;
      const event = draft.kind==="opening" ? openingRows().find(o=>o.line_id===draft.lineId) :
        draft.eventId && state.events.find(e=>e.id===draft.eventId &&
          (draft.kind==="match" ? canMatch(e) : canReverse(e)));
      check(draft.kind==="opening" || draft.kind==="reverse" ? event :
        state.can_post && (!draft.eventId || event) && (!banking.includes(draft.kind) || state.can_manage),
        "Для цієї дати операція недоступна. Перевірте права та журнал.");
      begin(draft.kind,event);
      if (!$("currency").disabled) $("currency").value = draft.code;
      setup();
      for (const [id,v] of Object.entries(draft.fields)) {
        if (id==="statement") statementOptions();
        $(id).value = v;
        if ($(id).options && !$(id).value) $(id).selectedIndex = 0;
      }
      if (draft.kind==="settle" && value("debt")) updateDebt(true);
      dirty = true;
      choose(activeTab);
      return "Відновлено чернетку. Перевірте дату, реквізити й розрахунок за оновленими даними.";
    });
  }
  $("report").onsubmit = e => { e.preventDefault(); reload(); };
  $("todayButton").onclick = () => reload(true);
  function options(id,opts,placeholder) {
    $(id).replaceChildren(...(placeholder ? [new Option(placeholder,"")] : []),
      ...opts.map(([key,label]) => new Option(label,String(key))));
  }
  const codeOptions = codes.map(c => [c,c]);
  options("currency",codeOptions);
  for (const id of ["source","target"]) options(id,[...codeOptions,["UAH","UAH"]]);
  options("eventCurrency",codeOptions,"Усі валюти");
  options("eventKind",Object.entries(kinds),"Усі операції");

  function sum(rows,key) {
    if (!rows.length || rows.some(r => r[key] == null)) return null;
    const total = rows.reduce((acc,r) => acc + cents(r[key]),0n);
    const digits = (total < 0n ? -total : total).toString().padStart(3,"0");
    return (total < 0n ? "-" : "") + digits.slice(0,-2) + "." + digits.slice(-2);
  }
  const signed = n => (n != null && cents(n)>0n ? "+" : "") + decimal(n);
  const signClass = n => n == null || cents(n)===0n ? "" : cents(n)>0n ? "positive" : "negative";
  function comparison(rows) {
    const chart = $("comparison");
    chart.replaceChildren(element("h3","Вплив на фінансовий результат, грн"));
    const values = results.map(key => ({key,n:sum(rows,key)}));
    if (values.some(v=>v.n==null)) {
      chart.append(element("p","Для порівняння потрібні облікові дані за вибрану дату."));
      return;
    }
    const abs = n => n<0n ? -n : n;
    const max = values.reduce((m,v)=>abs(cents(v.n))>m ? abs(cents(v.n)) : m,1n);
    const draw = (tag,attrs) => {
      const node = document.createElementNS("http://www.w3.org/2000/svg",tag);
      for (const [k,v] of Object.entries(attrs)) node.setAttribute(k,v);
      return node;
    };
    function row(name,n) {
      const line = element("div",null,"row between");
      line.append(element("span",name),element("strong",signed(n),signClass(n)));
      chart.append(line);
    }
    for (const {key,n} of values) {
      row(labels[key],n);
      const svg = draw("svg",{viewBox:"0 0 1000 13",preserveAspectRatio:"none","aria-hidden":"true"});
      const width = Number(abs(cents(n))*500n/max);
      svg.append(draw("rect",{x:0,y:2,width:1000,height:9,rx:4,fill:"#dfece8"}),
        draw("rect",{x:cents(n)<0n ? 500-width : 500,y:2,width,height:9,rx:3,
          fill:cents(n)<0n ? "#ad5139" : "#097662"}),
        draw("line",{x1:500,x2:500,y1:0,y2:13,stroke:"#678782","stroke-width":1.5}));
      chart.append(svg);
    }
    row("Результат за всіма валютами",sum(values,"n"));
  }
  function openingRows() {
    return state.can_open ? (state.openings || []).filter(o=>Number.isSafeInteger(o.line_id) && o.line_id>0 &&
      (o.kind==="bank" ? codes.includes(o.code) : ["receivable","payable"].includes(o.kind))) : [];
  }
  function openingLabel(o) {
    return "Проводка №"+o.journal_id+" · рядок №"+o.line_id+" · рахунок "+o.account+" · "+uah(o.uah);
  }
  function initialBalances() {
    const rows = openingRows();
    show("initial",rows.length>0);
    if (!rows.length) { display("openings",""); return; }
    table("openings","Початкові залишки",["Проводка","Стаття","Рахунок","В обліку, грн","Дія"],
      rows.map(o=>{
        const title = pair("№"+o.journal_id+" · "+day(o.day),"Рядок №"+o.line_id);
        if (o.description) title.append(element("small",o.description));
        const bank = o.kind==="bank" && state.banks.find(b=>b.id===o.bank_id);
        const account = pair(o.account,bank?.name);
        const actions = element("div",null,"btns");
        const select = button("Внести залишок",()=>begin("opening",o));
        select.dataset.opening = o.line_id;
        actions.append(select);
        return [title,pair(labels[o.kind],o.kind==="bank" ? o.code : "За документом"),
          account,decimal(o.uah),actions];
      }));
  }
  function summary() {
    const rows = state.totals.filter(r=>codes.includes(r.code));
    display("today",day(state.day) + " · грн");
    $("metrics").replaceChildren(...balances.map(key => {
      const n = sum(rows,key + "_uah");
      const card = element("div",labels[key],"metric");
      card.append(element("strong",decimal(n),signClass(n)==="negative" ? "negative" : ""));
      return card;
    }));
    $("warnings").replaceChildren(...state.warnings.map(x=>element("li",x)));
    initialBalances();
    table("totals","Суми за валютами",["Валюта",...balances.map(k=>labels[k]),"Реалізовані, грн","Нереалізовані, грн"],
      rows.map(row=>[status(row.code),...balances.map(k=>pair(decimal(row[k]),uah(row[k+"_uah"]))),
        signed(row.realized),signed(row.unrealized)]),
      "На цю дату немає даних за валютами.");
    comparison(rows);
    display("yearTitle","Доходи та витрати з 01.01." + state.day.slice(0,4) + " до " + day(state.day) + ", грн");
    table("yearRows","Доходи та витрати за рік до дати звіту",["Валюта","Дохід · 714","Витрати · 945",
      "Дохід · 711","Витрати · 942","Вплив на кошти · 312"],
      rows.map(r=>[r.code,decimal(r.gain),decimal(r.loss),decimal(r.spread_gain),decimal(r.spread_loss),
        signed(r.cash_effect)]),"Немає даних за вибраний період.");
  }
  $("details").onclick = () => choose("balances");
  $("journal").onclick = () => choose("history");
  function balanceRows() {
    table("banks","Рахунки",["Назва","Рахунок обліку","Валюта","Залишок","В обліку, грн"],
      state.banks.map(b=>[b.name,b.account,status(b.code),
        decimal(b.code==="UAH" ? b.uah : b.amount),decimal(b.uah)]),"Немає доступних рахунків.");
    const debts = state.debts.filter(d=>!value("debtKind") || d.kind===value("debtKind"));
    display("debtCount","Записів · " + debts.length);
    table("debts","Заборгованість",["Контрагент","Документ","Залишок","В обліку, грн","Дії"],
      debts.map(d=>{
        const actions = element("div",null,"btns");
        if (state.can_post && state.can_manage && cents(d.amount)>0n) {
          const settle = button("Погасити",()=>begin("settle",d));
          settle.dataset.debt = d.id;
          actions.append(settle);
        }
        return [pair(d.counterparty,labels[d.kind]),d.reference,decimal(d.amount)+" "+d.code,
          decimal(d.uah),actions.childElementCount ? actions : "—"];
      }),"За цим відбором заборгованості немає.");
  }
  $("debtKind").onchange = balanceRows;
  function evidence(container,urls) {
    for (const raw of new Set(urls || [])) {
      let url;
      try { url = new URL(raw); } catch { continue; }
      if (url.protocol !== "https:" || url.hostname !== "bank.gov.ua" ||
          url.port || url.username || url.password) continue;
      const link = element("a","Джерело курсу НБУ");
      link.href = url.href;
      link.target = "_blank";
      link.rel = "noopener noreferrer";
      link.referrerPolicy = "no-referrer";
      const line = element("small");
      line.append(link);
      container.append(line);
    }
  }
  $("lookup").oninput = resetQuote;
  $("swap").onclick = () => {
    const source = value("source");
    $("source").value = value("target");
    $("target").value = source;
    resetQuote();
  };
  $("lookup").onsubmit = e => {
    e.preventDefault();
    resetQuote();
    run(async () => {
      const source = value("source"), target = value("target"), date = value("quoteDay");
      check(source!==target,"Оберіть дві різні валюти.");
      const body = {source,target,day:date,amount:amount("quantity")};
      const data = await api(prefix()+"/quote",body);
      check(data.source===source && data.target===target && data.day===date);
      const result = $("rateResult");
      result.append(element("strong",decimal(data.amount)+" "+source+" = "+decimal(data.result)+" "+target),
        element("p","Офіційний курс на " + day(date)));
      for (const term of ["source","target"]) {
        if (data[term] !== "UAH")
          result.append(element("small","1 " + data[term] + " = " + uah(data[term+"_rate"])));
      }
      evidence(result,data.urls);
      show("rateResult",true);
    });
  };
  function breakdown(container,record) {
    if (!record.breakdown?.length) return;
    const details = element("details");
    details.append(element("summary","Переоцінка за об’єктами"));
    for (const b of record.breakdown) {
      const line = pair(b.label, decimal(b.amount) + " " + record.code);
      line.append(element("small",uah(b.before)+" → "+uah(b.after)),
        element("small","Результат · "+signed(b.delta)+" грн",signClass(b.delta)));
      details.append(line);
    }
    container.append(details);
  }
  const availableLines = () => (state.statement_lines || []).filter(l=>Number.isSafeInteger(l.id) && l.id>0);
  function canMatch(e) {
    return state.can_manage && state.can_post && ["buy","sell"].includes(e.kind) &&
      !e.reversed && !e.statement_line_id && availableLines().some(l=>e.match_ids?.includes(l.id));
  }
  function canReverse(e) {
    return e.can_reverse === true && !e.reversed && e.kind!=="reverse";
  }
  function journal() {
    const rows = state.events.filter(r=>(!value("eventCurrency") || value("eventCurrency")===r.code)
      && (!value("eventKind") || value("eventKind")===r.kind));
    display("eventCount","Записів · " + rows.length);
    table("operations","Журнал",["Документ","Операція","Сума","Курс НБУ","Еквівалент, грн","Результат, грн","Проведення"],
      rows.map(e=>{
        const title = pair(e.reference,day(e.day) + " · №" + e.id);
        breakdown(title,e);
        if (e.lines?.length || e.urls?.length) {
          const details = element("details");
          details.append(element("summary","Рахунки й курс"));
          if (e.reversal_of) details.append(element("small","Сторно запису №"+e.reversal_of));
          if (e.actor_id) details.append(element("small","Користувач №"+e.actor_id));
          if (e.rate_day) details.append(element("small","Курс за "+day(e.rate_day)));
          if (e.actual_uah) details.append(element("small","За випискою · "+uah(e.actual_uah)));
          for (const l of e.lines || [])
            details.append(element("small",l.account + " · Дт " + decimal(l.debit) + " · Кт " + decimal(l.credit)));
          evidence(details,e.urls);
          title.append(details);
        }
        const info = element("div");
        for (const k of results) {
          if (e[k]!=null && cents(e[k])!==0n) info.append(pair(signed(e[k]),labels[k]));
        }
        const actions = element("div");
        actions.append(element("small",e.opening_journal_id ? "Початкова проводка №"+e.opening_journal_id :
          e.journal_id ? "Проводка №"+e.journal_id : "Без проводки"));
        if (e.opening_line_id) actions.append(element("small","Рядок №"+e.opening_line_id));
        if (e.statement_line_id) actions.append(element("small","Виписка · рядок №"+e.statement_line_id));
        if (e.reversed) actions.append(status("Сторновано","gray"));
        if (canMatch(e)) {
          const match = button("Звірити з випискою",()=>begin("match",e));
          match.dataset.match = e.id;
          actions.append(match);
        }
        if (canReverse(e)) {
          const reverse = button("Сторнувати",()=>begin("reverse",e),"caution");
          reverse.dataset.event = e.id;
          actions.append(reverse);
        }
        const rate = e.rate_day && e.rate_day !== e.day ? pair(decimal(e.rate),day(e.rate_day)) : decimal(e.rate);
        return [title,kinds[e.kind],pair(decimal(e.amount),e.code),rate,
          decimal(e.uah),info.childElementCount ? info : "—",actions];
      }),"За цим відбором операцій немає.");
  }
  $("eventCurrency").onchange = $("eventKind").onchange = journal;

  function begin(kind = "receivable",item = null) {
    if (!discard()) return;
    clearDraft();
    const opening = kind==="opening";
    related = ["reverse","match","opening"].includes(kind) ? item : null;
    options("kind",Object.entries(kinds).filter(([key])=>related ? key===kind :
      !["reverse","match","opening"].includes(key) && (state.can_manage || !banking.includes(key))));
    $("kind").value = kind;
    const chooseCurrency = opening && item.kind!=="bank";
    if (chooseCurrency) options("currency",codeOptions,"Оберіть валюту документа");
    else $("currency").value = item?.code || "USD";
    $("kind").disabled = !!related;
    $("currency").disabled = !!related && !chooseCurrency;
    $("opDay").disabled = opening;
    $("opDay").value = opening ? item.day : state.day;
    $("opDay").max = state.day;
    display("entryTitle",opening ? "Початковий залишок · рядок №"+item.line_id :
      related ? kinds[kind]+" · запис №"+related.id : "Нова операція");
    display("new",related ? kinds[kind] : "Нова операція");
    show("new",true);
    setup();
    if (item && kind==="settle") {
      $("debt").value = String(item.id);
      updateDebt();
    }
    choose("entry");
    $("entry").scrollIntoView({block:"nearest"});
  }
  $("new").onclick = () => {
    if (dirty || related) choose("entry");
    else begin();
  };
  $("open").onclick = () => begin("revalue");
  $("discard").onclick = () => {
    if (!discard()) return;
    clearDraft();
    show("new",state.can_post);
    choose("overview");
  };
  function linkedBank(b) {
    return [b.id,b.name + " · " + b.account + " · " + b.code];
  }
  function statementOptions() {
    const kind = value("kind"), field = $("statement"), matching = kind==="match";
    field.parentElement.hidden = field.disabled = !matching && kind!=="buy" && kind!=="sell";
    field.required = matching;
    const bank = Number(value("uahBank"));
    const lines = field.disabled ? [] : availableLines().filter(l=>matching ?
      related?.match_ids?.includes(l.id) : l.bank_id===bank && (kind==="buy" ? cents(l.amount)<0n : cents(l.amount)>0n));
    options("statement",lines.map(l=>[l.id,[day(l.day),l.number || "№"+l.id,signed(l.amount)+" грн",
      "рядок №"+l.id].join(" · ")]),matching ? "Оберіть рядок" : "Без прив’язки до виписки");
    display("statementHelp", matching ?
      "Звірте призначення, суму та дату за випискою. Нової проводки не буде." :
      "Якщо операція вже є у виписці, виберіть відповідний рядок. Якщо виписку завантажите згодом, звірте операцію в журналі.");
  }
  $("uahBank").onchange = statementOptions;
  function setup() {
    const kind = value("kind"), code = value("currency");
    const start = ["receivable","payable"].includes(kind);
    const exchange = ["buy","sell"].includes(kind);
    const settlement = kind==="settle", opening = kind==="opening";
    const needs = {
      amount:start || exchange || settlement || opening, actual:exchange, debt:settlement,
      partner:start || (opening && related.kind!=="bank"), account:start,
      bank:exchange || settlement, uahBank:exchange
    };
    $("amount").value = $("actual").value = "";
    display("amountLabel",code ? "Сума, " + code : "Сума у валюті");
    options("partner",state.counterparties.map(c=>[c.id,c.name]),"Оберіть контрагента");
    options("account",state.accounts.filter(a=>a.kind===kind).map(a=>[a.id,a.code+" · "+a.name]),
      "Оберіть рахунок");
    options("bank",state.banks.filter(b=>b.code===code).map(linkedBank),"Оберіть рахунок");
    options("uahBank",state.banks.filter(b=>b.code==="UAH").map(linkedBank),"Оберіть рахунок");
    options("debt",state.debts.filter(d=>d.code===code && cents(d.amount)>0n)
      .map(d=>[d.id,[d.counterparty,d.reference,labels[d.kind],decimal(d.amount)+" "+d.code].join(" · ")]),
      "Оберіть борг");
    const missing = [];
    for (const [id,on] of Object.entries(needs)) {
      const field = $(id);
      field.disabled = !on;
      field.parentElement.hidden = !on;
      if (on && field.options?.length===1) missing.push(field.parentElement.firstChild.textContent.trim());
    }
    statementOptions();
    $("preview").disabled = !!missing.length;
    const tips = {
      opening:opening && (openingLabel(related)+" · "+labels[related.kind]+". Звірте суму за документом. Нової проводки не буде."),
      receivable:"Запишіть суму, яку має сплатити покупець. Виберіть відповідний рахунок доходів.",
      payable:"Виберіть рахунок активу або витрат і вкажіть суму боргу перед постачальником.",
      buy:"Введіть гривневу суму списання за випискою. Обмінний результат обчислюється окремо від курсових різниць.",
      sell:"Введіть гривневу суму надходження за випискою без урахування банківської комісії.",
      settle:"Оберіть борг, відповідний рахунок і вкажіть повну або часткову суму платежу.",
      revalue:"Перевірте всі залишки й відкриті борги в " + code + " на обрану дату. ERP перерахує їх за курсом НБУ.",
      match:related && ("Звірка · " + related.reference + " · " + day(related.day) + " · " +
        kinds[related.kind] + " · " + uah(related.actual_uah) + ". Укажіть підставу звірки."),
      reverse:related && ("Сторно · " + related.reference + " · " + day(related.day) +
        " · " + kinds[related.kind] + ". Вкажіть підставу для виправлення.")
    };
    display("instructions",missing.length ?
      "Немає даних для вибору в полях «" + missing.join("», «") + "». Перевірте валюту й налаштування підприємства."
      : tips[kind]);
  }
  function updateDebt(retainAmount = false) {
    const selected = state.debts.find(d=>d.id===Number(value("debt")));
    if (!retainAmount) $("amount").value = "";
    if (!selected) {
      display("instructions","Оберіть борг, відповідний рахунок і вкажіть повну або часткову суму платежу.");
      return;
    }
    const direction = selected.kind==="payable" ? "Виплата" : "Надходження";
    display("instructions",direction+" · "+selected.counterparty+" · "+selected.reference+
      ". Залишок боргу "+decimal(selected.amount)+" "+selected.code+". Перевірте суму за випискою.");
  }
  $("operation").oninput = () => { dirty = true; note(); };
  $("kind").onchange = $("currency").onchange = setup;
  $("debt").onchange = () => updateDebt();

  function requestData() {
    const kind = value("kind"), day = value("opDay"), code = value("currency"), reference = value("reference");
    check(state && value("asOf")===state.day && day && day<=state.day);
    check(reference.length>=3, "Укажіть номер документа або підставу операції щонайменше з трьох символів.");
    const body = {kind,day,code,reference};
    if (kind==="reverse") {
      check(related && canReverse(related) && related.code===code);
      body.event_id = related.id;
    } else if (kind==="opening") {
      check(openingRows().includes(related) && day===related.day && codes.includes(code));
      body.opening_line_id = related.line_id;
      body.amount = amount("amount");
      if (related.kind==="bank") check(code===related.code);
      else {
        body.counterparty_id = Number(value("partner"));
        check(state.counterparties.some(c=>c.id===body.counterparty_id),"Оберіть контрагента за документом.");
      }
    } else {
      check(state.can_post && (!banking.includes(kind) || state.can_manage));
      if (kind==="match") {
        check(related && canMatch(related) && related.code===code);
        body.event_id = related.id;
      } else if (kind!=="revalue") body.amount = amount("amount");
      if (kind==="receivable" || kind==="payable") {
        body.counterparty_id = Number(value("partner"));
        body.account_id = Number(value("account"));
      } else if (kind==="settle") {
        body.debt_id = Number(value("debt"));
        body.bank_id = Number(value("bank"));
        const d = state.debts.find(d=>d.id===body.debt_id && d.code===code);
        check(d && cents(body.amount)<=cents(d.amount),"Платіж перевищує залишок боргу.");
      } else if (kind==="buy" || kind==="sell") {
        body.bank_id = Number(value("bank"));
        body.uah_bank_id = Number(value("uahBank"));
        body.actual_uah = amount("actual");
      }
      if (kind==="match" || kind==="buy" || kind==="sell") {
        const id = Number(value("statement"));
        const line = availableLines().find(l=>l.id===id);
        if (kind==="match") {
          check(line && related.match_ids.includes(id),"Виберіть рядок виписки для цієї операції.");
        } else {
          const expected = cents(body.actual_uah) * (kind==="buy" ? -1n : 1n);
          const fits = l=>l.bank_id===body.uah_bank_id && cents(l.amount)===expected;
          if (id) check(line && fits(line),"Перевірте рахунок, напрям і гривневу суму рядка виписки.");
          else if (kind==="buy" && availableLines().some(l=>fits(l) && l.day===body.day))
            throw new Problem("Списання вже є у виписці. Виберіть відповідний рядок.");
        }
        if (line) body.statement_line_id = line.id;
      }
    }
    const key = JSON.stringify([companyId,body]);
    if (!retries.has(key)) retries.set(key,Array.from(crypto.getRandomValues(new Uint8Array(16)),
      n=>n.toString(16).padStart(2,"0")).join(""));
    return {...body,request_key:retries.get(key)};
  }
  function preview(body,p) {
    check(p.code===body.code && p.kind===body.kind && p.day===body.day && p.hash);
    const details = $("previewInfo");
    details.replaceChildren();
    display("decisionTitle",kinds[p.kind]+" · "+p.code);
    const facts = [day(body.day) + " · " + body.reference];
    for (const id of ["debt","partner","account","bank","uahBank"]) {
      if (!$(id).disabled) facts.push($(id).selectedOptions[0].textContent);
    }
    if (body.kind==="opening") {
      facts.push(openingLabel(related));
      if (related.description) facts.push(related.description);
    } else if (related) facts.push("Запис №"+related.id+" · "+related.reference);
    if (body.statement_line_id) facts.push("Виписка · "+$("statement").selectedOptions[0].textContent);
    display("accept",body.kind==="opening" ? "Зберегти початковий залишок" :
      body.kind==="match" ? "Звірити з випискою" : body.kind==="reverse" ?
      "Підтвердити сторно" : "Провести в обліку");
    display("decisionInfo",facts.join("\n"));
    function detail(name,text) {
      const line = element("div",null,"row");
      line.append(element("span",name),element("strong",text));
      details.append(line);
    }
    if (p.amount!=null && !p.breakdown?.length) detail("Сума у валюті",decimal(p.amount)+" "+p.code);
    if (p.rate!=null) detail("Курс НБУ за одиницю на "+day(p.rate_day || p.day),uah(p.rate));
    if (p.uah!=null) detail(related ? "Еквівалент первинного запису" :
      p.breakdown?.length ? "Чиста вартість після переоцінки" : "В обліку",uah(p.uah));
    if (body.actual_uah) detail("За випискою",uah(body.actual_uah));
    for (const k of results) if (p[k]!=null && cents(p[k])!==0n) detail(labels[k],signed(p[k])+" грн");
    breakdown(details,p);
    evidence(details,p.urls);
    table("lines","Проводки",["Рахунок","Дебет, грн","Кредит, грн"],
      p.lines.map(l=>[l.account,decimal(l.debit),decimal(l.credit)]),
      body.kind==="opening" ? "Використано наявну проводку. Сума в обліку не зміниться." : "Операція не потребує проводок.");
    decision = {snapshot:state,body,hash:p.hash};
    $("decision").showModal();
    $("decision").scrollTop = 0;
  }
  $("operation").onsubmit = e => {
    e.preventDefault();
    run(async () => {
      const body = requestData();
      const p = await api(prefix()+"/preview",body);
      preview(body,p);
    });
  };
  $("back").onclick = closeDecision;
  $("decision").oncancel = closeDecision;
  $("decisionForm").onsubmit = e => {
    e.preventDefault();
    if (!decision) return;
    const {snapshot,body,hash} = decision;
    closeDecision();
    run(async () => {
      check(snapshot===state && JSON.stringify(requestData())===JSON.stringify(body));
      const posted = await api(prefix()+"/post",{...body,hash});
      check(posted.id);
      clearDraft();
      retries.clear();
      $("eventKind").value = $("eventCurrency").value = "";
      choose("history");
      const message = "Збережено запис №" + posted.id +
        (posted.journal_id ? " · проводка №" + posted.journal_id : "") + ".";
      try { await refresh(snapshot.day); }
      catch {
        clearCompany();
        throw new Problem(message + " Не вдалося оновити звіт. Перевірте журнал перед наступною операцією.");
      }
      return message;
    });
  };

  function render() {
    const {day,today,can_post} = state;
    $("asOf").disabled = false;
    $("asOf").value = day;
    $("asOf").max = today;
    pendingDate();
    resetQuote();
    $("lookup").reset();
    $("target").value = "UAH";
    $("quoteDay").value = day;
    $("quoteDay").max = today;
    summary();
    balanceRows();
    journal();
    show("new",can_post);
    show("open",can_post);
    show("companyArea",true);
    choose(tab);
  }
})();

(() => {
  "use strict";
  const $ = id => document.getElementById(id);
  const show = (id, on) => { $(id).hidden = !on; };
  const display = (id, text) => { $(id).textContent = text; };
  const value = id => $(id).value.trim();
  const day = iso => iso ? iso.split("-").reverse().join(".") : "—";
  const money = n => n == null ? "—" : String(n).replace(/\B(?=(\d{3})+(?!\d))/g, " ").replace(".", ",");
  const cents = n => BigInt(String(n).replace(".", ""));
  const active = n => n != null && cents(n) !== 0n;
  const labels = {
    submit:"Подати на погодження", approve:"Погодити", reject:"Відхилити", withdraw:"Відкликати",
    confirm:"Підтвердити в обліку", confirm_match:"Провести й звірити",
    reconcile:"Зіставити", expect:"Додати надходження"
  };
  const states = {
    draft:"Чернетка", pending:"На погодженні", approved:"Погоджено", rejected:"Відхилено",
    withdrawn:"Відкликано", confirmed:"Підтверджено", scheduled:"Майбутнє проведення", cancelled:"Скасовано"
  };
  const matches = {
    matched:"Зіставлено", unmatched:"Без відповідності", candidate:"Є варіант", partial:"Частково",
    ambiguous:"Кілька варіантів", conflict:"Розбіжність", reversed:"Сторновано", payroll:"Зарплатний платіж",
    fx:"Обмін валют"
  };
  const events = {
    submit:"Подано", approve:"Погоджено", reject:"Відхилено", withdraw:"Відкликано",
    confirm:"Підтверджено", confirm_match:"Проведено й звірено", reconcile:"Зіставлено", expect:"Надходження заплановано"
  };
  const sections = Array.from(document.querySelectorAll("nav button"));
  const prefix = () => "/companies/" + companyId + "/treasury";
  let token = "", companyId, state, controller, decision, tab = "overview", dirty = false, settings;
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
  function warnings(id, values) {
    $(id).replaceChildren(...Array.from(new Set(values), text => element("li",text)));
  }
  function amount(id, allowZero) {
    const raw = value(id).replace(",",".");
    const limit = id === "minimum" ? 16 : 14;
    check(/^\d+(?:[.]\d{1,2})?$/.test(raw) && raw.split(".")[0].length <= limit,
      "Вкажіть суму в гривнях з точністю до копійки. Не більше " + limit + " цифр до коми.");
    const [whole, fraction = ""] = raw.split(".");
    const result = whole.replace(/^0+(?=\d)/, "") + "." + fraction.padEnd(2,"0");
    check(allowZero || active(result), "Сума має бути більшою за нуль.");
    return result;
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
  $("showCalendar").onclick = () => {choose("calendar"); $("calendar").scrollIntoView();};
  $("horizon").onclick = () => {choose("overview"); $("days").focus();};

  function closeDecision() {
    decision = null;
    if ($("decision").open) $("decision").close();
    $("decisionForm").reset();
    display("decisionTitle","");
    display("decisionInfo","");
  }
  function clearDraft() {
    dirty = false;
    $("request").reset();
    show("request",false);
  }
  function clearCompany() {
    state = companyId = settings = null;
    retries.clear();
    closeDecision();
    clearDraft();
    show("companyArea",false);
    show("drill",false);
    $("settings").reset();
    show("changed",false);
    for (const id of ["filter","mode","lineFilter"]) $(id).selectedIndex = 0;
    for (const id of ["today","pendingCount","reconcileCount","metrics","warnings","resources","plot",
       "bounds","position","counterparty","resource","entries","count","range","calendarRows",
       "drillTitle","risks","events","matched","lines","unmatched"]) display(id,"");
    $("refresh").disabled = !value("company");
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
    if ([409,422].includes(response.status))
      throw new Problem(typeof data?.detail === "string" ? data.detail : "Звірте реквізити й оновіть дані.");
    check(response.ok && data);
    return data;
  }
  async function refresh(next = settings) {
    const data = await api(prefix() + (next ? "/forecast" : "/status"),next);
    check(data.company_id === companyId && companyId === Number(value("company")));
    state = data;
    settings = next;
    render();
  }
  async function write(path, data, message) {
    const target = prefix() + path;
    const hash = JSON.stringify([target,data]);
    if (!retries.has(hash)) retries.set(hash,Array.from(crypto.getRandomValues(new Uint8Array(16)),
      n => n.toString(16).padStart(2,"0")).join(""));
    const result = await api(target, {...data,request_key:retries.get(hash)});
    check(result.id);
    retries.delete(hash);
    if (path === "/requests") {
      clearDraft();
      $("filter").value = "all";
    }
    try {
      await refresh();
    } catch {
      clearCompany();
      throw new Problem(message + " Не вдалося оновити список. Перевірте його перед новою операцією.");
    }
    return message;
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
  $("refresh").onclick = () => {
    if (!discard()) return;
    if (!state) return run(switchCompany);
    clearDraft();
    run(() => refresh());
  };

  function source(kind, id) {
    return state.resources.find(r => r.kind === kind && r.id === id)?.name ||
      (kind === "bank" ? "Рахунок" : kind === "cash" ? "Каса" : "Джерело") + " №" + (id ?? "—");
  }
  function chart() {
    const {calendar, total} = state;
    const plot = $("plot");
    display("bounds","");
    if (!calendar.length || calendar.some(d => d.closing == null) || total.minimum == null) {
      plot.replaceChildren(element("p","Для побудови графіка потрібні підтверджені залишки."));
      return;
    }
    const balances = calendar.map(d => cents(d.closing));
    const minimum = cents(total.minimum);
    const low = balances.reduce((a,b) => a < b ? a : b,minimum);
    const high = balances.reduce((a,b) => a > b ? a : b,minimum);
    const y = n => low === high ? 100 : 12 + Number((high - n) * 176n / (high - low));
    const x = i => calendar.length === 1 ? 500 : 8 + Math.round(984 * i / (calendar.length-1));
    function shape(tag, attrs) {
      const node = document.createElementNS("http://www.w3.org/2000/svg",tag);
      for (const [k,v] of Object.entries(attrs)) node.setAttribute(k,v);
      return node;
    }
    const svg = shape("svg",{viewBox:"0 0 1000 200",preserveAspectRatio:"none",role:"img"});
    svg.setAttribute("aria-label","Щоденний залишок коштів. Числові значення у платіжному календарі.");
    for (const step of [12,56,100,144,188])
      svg.append(shape("line",{x1:0,x2:1000,y1:step,y2:step,stroke:"#bdd8ce","stroke-dasharray":"3 6"}));
    const points = balances.map((n,i) => x(i) + "," + y(n)).join(" ");
    svg.append(shape("polygon",{points:x(0)+",200 "+points+" "+x(calendar.length-1)+",200",fill:"#12836719"}));
    svg.append(shape("line",{x1:0,x2:1000,y1:y(minimum),y2:y(minimum),stroke:"#af6831",
      "stroke-width":2,"stroke-dasharray":"8 6"}));
    svg.append(shape("polyline",{points,stroke:"#086956","stroke-width":4,fill:"none",
      "stroke-linecap":"round","stroke-linejoin":"round"}));
    balances.forEach((v,i) => {
      if (!i || i === balances.length-1 || v !== balances[i-1])
        svg.append(shape("circle",{cx:x(i),cy:y(v),r:6,fill:v < minimum ? "#a64225" : "#086956"}));
    });
    plot.replaceChildren(svg);
    for (const i of new Set([0,calendar.length-1])) {
      const d = calendar[i];
      $("bounds").append(element("span",day(d.date) + " · " + money(d.closing)));
    }
  }
  function overview() {
    const {total,resources,calendar} = state;
    display("today",day(state.as_of) + " · грн");
    $("metrics").replaceChildren(...[
      ["Обліковий залишок",total.balance],["У резерві",total.reserved],
      ["Прогноз на " + day(calendar.at(-1)?.date),total.closing],["Доступно зараз",total.available]
    ].map(([label,n]) => {
      const card = element("div",label,"metric");
      card.append(element("strong",money(n),String(n).startsWith("-") ? "negative" : ""));
      return card;
    }));
    const notes = [...state.warnings];
    for (const r of resources) {
      if (r.blocked) notes.push(r.name + " — доступність коштів потребує перевірки.");
      for (const issue of r.warnings) notes.push(r.name + " · " + issue);
    }
    if (total.first_gap)
      notes.push("Перша нестача коштів відносно мінімуму прогнозується " + day(total.first_gap) + ".");
    warnings("warnings",notes);
    table("resources","Залишки за рахунками",["Джерело","Рахунок обліку","Залишок","Резерв","Доступно"],
      resources.map(r => [pair(r.name,(r.kind==="bank" ? "Банк" : "Каса") + " · " + r.currency),r.account_code,
        money(r.balance),money(r.reserved),r.blocked ? status("Перевірити","warn") : money(r.available)]),
      "Немає гривневих рахунків або кас.");
    chart();
    $("position").replaceChildren(
      pair(money(total.minimum),"Мінімальний залишок, грн"),
      pair(money(total.shortfall),"Найбільша нестача до мінімуму, грн"));
    show("changed",false);
    $("days").value = settings?.days ?? 30;
    $("minimum").value = (settings?.minimum ?? "0.00").replace(".",",");
  }
  $("settings").oninput = () => show("changed",true);
  $("settings").onsubmit = e => {
    e.preventDefault();
    if (!discard()) return;
    run(async () => {
      const days = Number(value("days"));
      check(Number.isInteger(days) && days > 0 && days <= 90);
      const minimum = amount("minimum",true);
      clearDraft();
      await refresh({days,minimum});
      $("overview").scrollIntoView();
      return "Прогноз оновлено.";
    });
  };
  function draft() {
    choose("payments");
    if (!$("request").hidden) return;
    const options = state.resources.map(r => new Option(r.name + (r.blocked ? " · потрібна звірка" :
      " · доступно " + money(r.available) + " грн"), r.kind + ":" + r.id));
    $("resource").replaceChildren(new Option("Оберіть джерело",""), ...options);
    $("counterparty").replaceChildren(new Option("Оберіть контрагента",""),
      ...state.counterparties.map(c => new Option(c.name,c.id)));
    $("due").min = $("due").value = state.as_of;
    show("request",true);
    $("direction").onchange();
    $("request").scrollIntoView();
    if (!options.length || !state.counterparties.length)
      note("Щоб створити операцію, додайте контрагента й гривневий рахунок або касу.",true);
  }
  $("create").onclick = $("new").onclick = draft;
  $("cancel").onclick = () => {if (discard()) {clearDraft(); note();}};
  $("request").oninput = () => {dirty = true; note();};
  $("direction").onchange = () => display("submit",value("direction")==="outgoing" ? labels.submit : labels.expect);
  $("request").onsubmit = e => {
    e.preventDefault();
    run(() => {
      check(state.can_manage);
      const [kind, id] = value("resource").split(":");
      const resource_id = Number(id), counterparty_id = Number(value("counterparty"));
      check(state.resources.some(r => r.id===resource_id && r.kind===kind) &&
        state.counterparties.some(c => c.id===counterparty_id));
      check(value("number") && value("purpose").length >= 3, "Укажіть номер і призначення платежу.");
      const body = {resource_id,kind,counterparty_id,number:value("number"),direction:value("direction"),
        payment_date:value("due"),amount:amount("amount",false),description:value("purpose")};
      return write("/requests",body,body.direction === "outgoing" ?
        "Заявку подано на погодження." : "Надходження додано до очікуваних.");
    });
  };
  function openDecision(title, info, action, fn) {
    if (!discard()) return;
    clearDraft();
    const why = ["withdraw","reject"].includes(action);
    display("decisionTitle",title);
    display("decisionInfo",info);
    display("accept",labels[action]);
    $("reason").required = why;
    $("reason").disabled = !why;
    show("why",why);
    decision = {fn,snapshot:state,why};
    $("decision").showModal();
  }
  $("back").onclick = closeDecision;
  $("decision").oncancel = closeDecision;
  $("decisionForm").onsubmit = e => {
    e.preventDefault();
    const {fn,snapshot,why} = decision;
    const reason = value("reason");
    if (why && reason.length < 3) { $("reason").value = ""; $("reason").reportValidity(); return; }
    closeDecision();
    run(() => { check(state && snapshot === state); return fn(reason); });
  };
  function act(p,action) {
    const details = [p.counterparty, day(p.date) + " · " + source(p.kind,p.resource_id),
      money(p.amount) + " грн", p.description];
    if (action === "confirm_match") {
      const line = state.reconciliation.lines.find(r => r.id === p.statement_line_id);
      details.push("Імпортований рядок виписки №" + p.statement_line_id +
        (line ? " · " + day(line.date) + " · " + money(line.amount) + " грн" : ""));
      details.push("Перевірте виписку. Підтвердження проведе платіж в обліку й одразу зіставить його з цим рядком. Доручення в банк не надсилається.");
    }
    if (action === "confirm")
      details.push("Буде проведено платіж у бухгалтерському обліку. Переконайтеся, що кошти вже надійшли або виплачені. Доручення в банк не надсилається.");
    if (action === "approve")
      details.push("Після погодження суму буде зарезервовано.");
    openDecision(labels[action] + " · №" + p.number,details.filter(Boolean).join("\n"),action,reason => {
      const body = {action};
      if (action === "confirm_match") body.statement_line_id = p.statement_line_id;
      if (["withdraw","reject"].includes(action)) body.reason = reason;
      return write("/payments/" + p.id + "/actions",body,events[action] + " · №" + p.number + ".");
    });
  }
  function entries() {
    const filter = value("filter");
    const rows = state.payments.filter(p => filter === "all" || p.state === filter ||
      filter === "overdue" && p.overdue || filter === "closed" && ["rejected","withdrawn","cancelled"].includes(p.state));
    display("count","Операцій · " + rows.length);
    display("pendingCount",state.payments.filter(p => p.state === "pending").length || "");
    table("entries","Заявки й платежі",["Документ","Контрагент","Сума, грн","Стан","Дії"],rows.map(p => {
      const identity = pair("№" + p.number,day(p.date) + " · " + source(p.kind,p.resource_id));
      if (p.history.length) {
        const log = element("details");
        log.append(element("summary","Історія"));
        for (const h of p.history) {
          const time = new Date(h.at).toLocaleString("uk-UA",{timeZone:"Europe/Kyiv"});
          const actor = h.actor_id && "Користувач №" + h.actor_id;
          const link = h.reconciliation_id && "Звірка №" + h.reconciliation_id;
          log.append(element("small",[time,events[h.action] ?? h.action,actor,link,h.reason].filter(Boolean).join(" · ")));
        }
        identity.append(log);
      }
      const buttons = element("div",null,"btns");
      const match = p.actions.includes("confirm_match");
      for (const action of p.actions) {
        if (!["submit","approve","reject","withdraw","confirm","confirm_match"].includes(action)) continue;
        if (match && action === "confirm") continue;
        if (action === "confirm_match" && !(Number.isSafeInteger(p.statement_line_id) && p.statement_line_id > 0))
          continue;
        const b = button(labels[action],()=>act(p,action),
          ["approve","confirm","confirm_match"].includes(action) ? "primary" : action==="reject" ? "caution" : "");
        b.dataset.action = action;
        b.dataset.id = p.id;
        buttons.append(b);
      }
      const tag = status(states[p.state] ?? p.state,
        p.state==="pending" ? "warn" : ["rejected","cancelled","withdrawn"].includes(p.state) ? "gray" : "");
      const marker = element("div");
      marker.append(tag);
      if (p.state === "scheduled")
        marker.append(element("small",p.direction === "outgoing" ? "У резерві" : "Надходження на дату проведення"));
      if (p.overdue) marker.append(element("small","Прострочено","negative"));
      return [identity,pair(p.counterparty,p.description),pair(money(p.amount),
        p.direction==="incoming" ? "Надходження" : "Виплата"),marker,buttons.childElementCount ? buttons : "—"];
    }),"За цим відбором операцій немає.");
  }
  $("filter").onchange = entries;

  function drill(row) {
    display("drillTitle","Операції на " + day(row.date));
    warnings("risks",row.risks);
    const payments = state.payments.filter(p => p.direction==="incoming" ?
      ["draft","scheduled"].includes(p.state) && !p.overdue && p.date === row.date :
      ["pending","approved","scheduled"].includes(p.state) && (p.overdue ? state.as_of : p.date) === row.date);
    table("events","Заплановані операції",["Платіж","Контрагент","Сума, грн","Стан"],payments.map(p => [
      pair("№" + p.number,day(p.date)),pair(p.counterparty,source(p.kind,p.resource_id)),
      pair(money(p.amount),p.direction==="incoming" ? "Надходження" : "Виплата"),states[p.state]
    ]),"Запланованих операцій немає.");
    show("drill",true);
    $("drill").scrollIntoView();
  }
  function calendar() {
    show("drill",false);
    display("events","");
    display("risks","");
    const days = state.calendar;
    display("range", days.length ? day(days[0].date) + " – " + day(days.at(-1).date) : "");
    const mode = value("mode");
    const rows = days.filter(d => mode==="all" || (mode==="active" ?
      active(d.incoming) || active(d.outgoing) : d.risks.length || active(d.gap)));
    table("calendarRows","Календар руху коштів",["Дата","Надходження","Виплати","Погоджено",
      "На розгляді","Залишок","Нестача"],rows.map(d => {
      const open = button(day(d.date),() => drill(d));
      if (d.risks.length) open.classList.add("caution");
      open.dataset.date = d.date;
      return [open,money(d.incoming),money(d.outgoing),money(d.approved),money(d.pending),
        money(d.closing),d.risks.length ? pair(money(d.gap),"Ризик за джерелом") :
          active(d.gap) ? status(money(d.gap),"red") : money(d.gap)];
    }),"За цим відбором днів немає.");
  }
  $("mode").onchange = calendar;
  function bank() {
    const {lines,unmatched_payments,matched_count} = state.reconciliation;
    const mode = value("lineFilter");
    const attention = line => !["matched","payroll","fx"].includes(line.status);
    const rows = lines.filter(line => mode === "all" || mode === "attention" && attention(line) || line.status === mode);
    display("matched","Зіставлено · " + matched_count);
    display("reconcileCount",lines.filter(attention).length || "");
    table("lines","Рядки виписки",["Рядок","Рахунок","Сума, грн","Не звірено","Стан","Платіж"],
      rows.map(line => {
        const name = source("bank",line.bank_account_id);
        const ids = line.candidate_ids;
        const ref = id => state.payments.find(p=>p.id === id);
        const paymentLabel = id => ref(id) ? "№" + ref(id).number : "ID " + id;
        let target = line.payment_id ? paymentLabel(line.payment_id) : ids.map(paymentLabel).join(", ") || "—";
        if (state.can_manage && line.status === "candidate" && ids.length === 1) {
          const id = ids[0], payment = ref(id);
          const details = [name,day(line.date) + " · " + money(line.amount) + " грн",
            "Платіж " + paymentLabel(id),payment?.counterparty,payment?.description,
            "Перевірте первинну виписку. Буде створено запис звірки без нового платежу."];
          const b = button("Зіставити " + paymentLabel(id),() => {
            openDecision("Рядок виписки №" + line.id,details.filter(Boolean).join("\n"),"reconcile",
              () => write("/reconcile",{line_id:line.id,payment_id:id},"Рядок виписки зіставлено."));
          });
          target = element("div",null,"btns");
          target.append(b);
        }
        const badge = element("div");
        badge.append(status(matches[line.status] ?? "Потрібна звірка",attention(line) ? "warn" : ""));
        for (const warning of line.warnings ?? []) badge.append(element("small",warning));
        return [pair("№" + line.id,day(line.date)),name,money(line.amount),money(line.unmatched_amount),badge,target];
      }),"За цим відбором рядків немає.");
    table("unmatched","Платежі без звірки",["Платіж","Дата","Рахунок","Сума, грн","Не звірено"],
      unmatched_payments.map(p => [pair("ID " + p.id,p.posted === false ? "Звірте проводки" : ""),
        day(p.date),source("bank",p.bank_account_id),money(p.amount),money(p.unmatched_amount ?? p.amount)]),
      "Немає платежів без звірки.");
  }
  $("lineFilter").onchange = bank;
  function render() {
    overview();
    entries();
    calendar();
    bank();
    for (const id of ["new","create"]) show(id,state.can_manage);
    if (!state.can_manage) clearDraft();
    show("companyArea",true);
    choose(tab);
  }
})();

(() => {
  "use strict";
  const $ = id => document.getElementById(id);
  const show = (id, on) => { $(id).hidden = !on; };
  const display = (id, text) => { $(id).textContent = text; };
  const value = id => $(id).value.trim();
  const day = iso => iso.split("-").reverse().join(".");
  const months = "Січень Лютий Березень Квітень Травень Червень Липень Серпень Вересень Жовтень Листопад Грудень".split(" ");
  const labels = {
    sales:"Чисті продажі", purchases:"Закупівлі запасів", payroll:"Нарахована зарплата",
    opex:"Операційні витрати", capex:"Капітальні витрати", cash_in:"Надходження", cash_out:"Виплати",
    net_flow:"Чистий рух коштів", opening_cash:"На початок", closing_cash:"На кінець"
  };
  const metrics = ["sales","purchases","payroll","opex","capex","cash_in","cash_out"];
  const indicators = [...metrics,"net_flow"];
  // Do not convert amounts to Number, including for large balances and percentages.
  const money = n => n == null ? "—" : String(n).replace(/\B(?=(\d{3})+(?!\d))/g, " ").replace(".", ",");
  const percent = n => n == null ? "—" : money(n) + " %";
  const describe = row => row.year + " · " + row.scenario + " · версія " + row.revision;
  const route = () => "/companies/" + companyId + "/budget";
  const field = (month, key) => $("m" + month + "_" + key);
  let token = "", companyId, state, controller, pending, preview, selected, editing, analysis, dirty = false;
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
  function clearAnalysis() {
    analysis = null;
    show("comparison", false);
    $("records").open = $("byMonth").open = false;
    for (const id of ["analysisTitle","asOf","forecastKpi","warnings","forecast","breakdown","sources","sourceCount",
                      "plot","chartMonths","trendValue"])
      display(id, "");
  }
  function clearPlan() {
    clearAnalysis();
    preview = selected = null;
    $("structure").open = false;
    for (const id of ["plan","saveArea","compareForm"]) show(id, false);
    for (const id of ["planTitle","state","planInfo","kpi","deficit","cash","operations"]) display(id, "");
    $("through").value = "";
  }
  function reset() {
    clearPlan();
    pending = editing = null;
    dirty = false;
    show("planForm", false);
    $("planForm").reset();
    $("saveArea").reset();
    for (const id of ["rows","draftInfo","draftTitle","counter"]) display(id, "");
    $("opening").removeAttribute("aria-invalid");
  }
  function clearCompany() {
    companyId = state = null;
    reset();
    show("companyArea", false);
    display("history", "");
    display("rights", "");
    $("refresh").disabled = !value("company");
  }
  const discard = () => !dirty || window.confirm("Скасувати незбережені зміни до бюджету?");
  function logout() {
    controller?.abort();
    controller = null;
    token = "";
    $("company").replaceChildren();
    clearCompany();
    $("login").reset();
    $("workspace").inert = $("login").inert = false;
    show("login", true);
    show("workspace", false);
    show("logout", false);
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
        "Відповідь не отримано. Перевірте збережені версії або повторіть запит.", true);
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
    if ([409,422].includes(response.status)) {
      clearAnalysis();
      throw new Problem(typeof data?.detail === "string" ? data.detail : "Перевірте рік, сценарій і суми.");
    }
    check(response.ok && data);
    return data;
  }
  function versions() {
    const any = state.plans.length > 0;
    show("versions", any);
    show("openPlan", any);
    show("newPlan", state.can_save);
    $("history").replaceChildren(...state.plans.map(row => new Option(describe(row), row.id)));
    display("rights", state.can_save ? "Кожне збереження створює окрему версію. Попередні суми залишаються в історії." :
      any ? "Можна відкривати версії та звіряти їх із фактом." : "Це підприємство ще не має збережених бюджетів.");
  }
  async function loadCompany() {
    clearCompany();
    if (!value("company")) return;
    companyId = Number(value("company"));
    const data = await api(route() + "/status");
    check(data.company_id === companyId && companyId === Number(value("company")));
    state = data;
    versions();
    show("companyArea", true);
    if (!state.plans.length && state.can_save) createDraft();
  }
  $("login").onsubmit = event => {
    event.preventDefault();
    run(async () => {
      const {email, password} = $("login").elements;
      const body = {email:email.value.trim(), password:password.value};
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
      await loadCompany();
    });
  };
  $("logout").onclick = () => { if (discard()) logout(); };
  window.addEventListener("pagehide", logout);
  window.addEventListener("beforeunload", event => {
    if (dirty) { event.preventDefault(); event.returnValue = true; }
  });
  $("company").onchange = $("refresh").onclick = () => {
    if (discard()) run(loadCompany);
    else $("company").value = companyId;
  };
  $("through").add(new Option("Оберіть місяць",""));
  months.forEach((name, i) => {
    for (const id of ["through","month"]) $(id).add(new Option(name, i + 1));
  });
  for (const key of indicators) $("indicator").add(new Option(labels[key], key));
  for (const name of ["Місяць",...metrics.map(k => labels[k])]) $("heads").append(element("div", name));
  function selectMonth() {
    const chosen = Number(value("month"));
    Array.from($("rows").children).forEach((row,i) => row.classList.toggle("selected", i+1 === chosen));
    $("repeat").disabled = chosen === 12;
  }
  $("month").onchange = selectMonth;
  function count() {
    const blank = [...$("rows").querySelectorAll("input")].filter(f => !f.value.trim()).length;
    display("counter", blank ? "Порожніх полів за рік — " + blank + " із 84." : "Суми заповнено за всі 12 місяців.");
  }
  function change() {
    dirty = true;
    clearPlan();
    note();
    count();
  }
  $("planForm").oninput = event => {
    if (event.target.id === "month") return;
    event.target.removeAttribute("aria-invalid");
    change();
  };
  function createDraft(source = null, revise = false) {
    reset();
    editing = {source,revise};
    $("year").value = source?.year ?? new Date().getFullYear();
    $("scenario").value = revise ? source.scenario : source ? "" : "Базовий";
    $("year").readOnly = $("scenario").readOnly = revise;
    $("opening").value = source ? source.opening_cash.replace(".", ",") : "";
    display("draftTitle", revise ? "Нова версія" : source ? "Новий сценарій" : "Новий бюджет");
    display("draftInfo", source ? "Основа — " + describe(source) + "." :
      "Вкажіть залишок на початок року та заплановані суми у гривнях з точністю до копійки.");
    months.forEach((name,i) => {
      const row = element("div", null, "month");
      row.append(element("strong", name));
      for (const key of metrics) {
        const label = element("label");
        const input = element("input");
        input.id = "m" + (i + 1) + "_" + key;
        input.setAttribute("aria-label", name + " · " + labels[key]);
        input.inputMode = "decimal";
        input.placeholder = "—";
        input.value = source ? source.months[i][key].replace(".", ",") : "";
        label.append(element("span", labels[key]), input);
        row.append(label);
      }
      $("rows").append(row);
    });
    $("month").value = 1;
    selectMonth();
    count();
    show("planForm", true);
    note();
  }
  $("newPlan").onclick = () => { if (discard()) createDraft(); };
  $("cancel").onclick = () => { if (discard()) { reset(); note(); } };
  $("clone").onclick = $("revise").onclick = event => {
    createDraft(selected, event.currentTarget.id === "revise");
    $("planForm").scrollIntoView();
  };
  function amount(input, month) {
    const raw = input.value.trim().replace(",", ".");
    if (!/^\d{1,16}(?:\.\d{1,2})?$/.test(raw)) {
      if (month) { $("month").value = month; selectMonth(); }
      input.setAttribute("aria-invalid","true");
      input.scrollIntoView({block:"center"});
      throw new Problem((input.getAttribute("aria-label") || "Кошти на 1 січня") +
        ". Вкажіть невід’ємну суму, до 16 цифр перед комою та до двох після неї.");
    }
    const [whole, fraction = ""] = raw.split(".");
    return whole.replace(/^0+(?=\d)/, "") + "." + fraction.padEnd(2,"0");
  }
  function fill(repeat) {
    const month = Number(value("month"));
    const values = metrics.map(key => repeat ? amount(field(month, key), month) : "0.00");
    let filled = 0;
    for (let m = repeat ? month + 1 : 1; m <= 12; m++) {
      metrics.forEach((key,i) => {
        const input = field(m,key);
        if (!input.value.trim()) {
          input.value = values[i].replace(".", ",");
          input.removeAttribute("aria-invalid");
          filled++;
        }
      });
    }
    if (filled) change();
    display("counter", "Заповнено полів — " + filled + ". " + $("counter").textContent);
  }
  $("repeat").onclick = () => run(() => fill(true));
  $("zeros").onclick = () => run(() => fill(false));
  function inputPlan() {
    const year = Number(value("year")), scenario = value("scenario").normalize("NFC").replace(/\s+/gu, " ");
    check(scenario && Number.isInteger(year) && year >= 2000 && year <= 9998, "Перевірте рік і назву сценарію.");
    if (!editing.revise) {
      check(!state.plans.some(p => p.year === year && p.scenario === scenario),
        "Такий сценарій уже є. Змініть назву або відкрийте останню версію та виберіть «Нова версія».");
    }
    return {year, scenario, opening_cash:amount($("opening")), months:months.map((_,i) => {
      const row = {month:i+1};
      for (const key of metrics) row[key] = amount(field(row.month, key),row.month);
      return row;
    })};
  }
  function table(id, title, columns, rows, highlight = false) {
    const t = element("table");
    t.setAttribute("aria-label", title);
    const head = t.createTHead().insertRow();
    for (const text of columns) {
      const th = element("th", text);
      th.scope = "col";
      head.append(th);
    }
    const body = t.createTBody();
    for (const values of rows) {
      const tr = body.insertRow();
      values.forEach((v,i) => {
        const td = tr.insertCell();
        td.dataset.col = i;
        td.textContent = v;
        if (i && String(v).startsWith("-")) td.className = "negative";
      });
    }
    if (highlight && body.lastChild) body.lastChild.className = "emphasis";
    $(id).replaceChildren(t);
  }
  function cards(id, entries) {
    $(id).replaceChildren();
    for (const [label,number] of entries) {
      const card = element("div",label,"metric");
      card.append(element("strong",money(number),String(number).startsWith("-") ? "negative" : ""));
      $(id).append(card);
    }
  }
  function warn(id, messages, deficit) {
    const list = [...new Set(messages)];
    if (deficit.length) list.push("Від’ємний залишок коштів на кінець місяця — " +
      deficit.map(m => months[m-1].toLowerCase()).join(", ") + ".");
    $(id).replaceChildren(...list.map(s => element("li",s)));
  }
  function renderPlan(plan, saved) {
    const t = plan.totals;
    display("planTitle", plan.scenario + " · " + plan.year);
    display("state", saved ? "Версія " + plan.revision : "Попередній розрахунок");
    const origin = state.plans.find(p => p.id === plan.derived_from_id);
    display("planInfo", [state.company_name, "Гривні", origin && "Основа — " + describe(origin),
                         plan.reason && "Причина зміни — " + plan.reason].filter(Boolean).join(" · "));
    cards("kpi", [["План продажів",t.sales],["Надходження",t.cash_in],
                  ["Виплати",t.cash_out],["Кошти на кінець року",t.closing_cash]]);
    warn("deficit",[],plan.deficit_months);
    for (const [id,keys] of [["cash",["opening_cash","cash_in","cash_out","net_flow","closing_cash"]],
                             ["operations",metrics.slice(0,5)]]) {
      const rows = [...plan.months,t].map((row, i) => [months[i] || "Рік",...keys.map(k => money(row[k]))]);
      table(id, id === "cash" ? "Рух коштів" : "Планові показники", ["Період",...keys.map(k => labels[k])],rows,true);
    }
    show("saveArea", !saved);
    show("compareForm", saved);
    if (saved) {
      selected = plan;
      const latest = !state.plans.some(row => row.year === plan.year && row.scenario === plan.scenario &&
          row.revision > plan.revision);
      show("revise", state.can_save && latest);
      show("clone", state.can_save);
    } else {
      show("why", editing.revise);
      $("reason").required = editing.revise;
      $("reason").disabled = !editing.revise;
      display("save", editing.revise ? "Зберегти нову версію" : "Зберегти бюджет");
    }
    show("plan",true);
    $("plan").scrollIntoView();
  }
  $("planForm").onsubmit = event => {
    event.preventDefault();
    run(async () => {
      clearPlan();
      const plan = inputPlan();
      const data = await api(route() + "/preview", plan);
      check(data.year === plan.year && data.months.length === 12);
      preview = plan;
      renderPlan(data,false);
      return "Перевірте суми перед збереженням.";
    });
  };
  $("saveArea").onsubmit = event => {
    event.preventDefault();
    run(async () => {
      check(state.can_save && preview && JSON.stringify(inputPlan()) === JSON.stringify(preview),
        "Спочатку повторіть розрахунок бюджету.");
      const body = {...preview};
      if (editing.revise) {
        check(value("reason").length >= 3, "Вкажіть причину зміни.");
        body.replaces_id = editing.source.id;
        body.reason = value("reason");
      } else if (editing.source) body.derived_from_id = editing.source.id;
      const facts = JSON.stringify([companyId,body]);
      if (pending?.facts !== facts) {
        const key = Array.from(crypto.getRandomValues(new Uint8Array(16)),
          n => n.toString(16).padStart(2,"0")).join("");
        pending = {facts,key};
      }
      const saved = await api(route() + "/plans", {...body,request_key:pending.key});
      check(saved.id && saved.year === body.year);
      reset();
      state.plans = [saved,...state.plans.filter(p => p.id !== saved.id)];
      versions();
      renderPlan(saved,true);
      return "Бюджет збережено. " + describe(saved) + ".";
    });
  };
  $("openPlan").onclick = () => {
    if (!discard()) return;
    run(async () => {
      const id = Number(value("history"));
      check(state.plans.some(p => p.id === id));
      reset();
      const plan = await api(route() + "/plans/" + id);
      check(plan.id === id);
      renderPlan(plan,true);
    });
  };
  function breakdown() {
    if (!analysis) return;
    const key = value("indicator");
    table("breakdown",labels[key],["Місяць","План","Факт","Відхилення","Зміна, %","Прогноз"],
      analysis.months.map(row => {
        const r = row.metrics[key];
        return [months[row.month-1],money(r.plan),money(r.actual),money(r.variance),percent(r.variance_pct),money(r.forecast)];
      }));
  }
  $("indicator").onchange = breakdown;
  function cashTrend(data) {
    // Scale only bar dimensions. Labels always show exact server amounts.
    const cents = n => BigInt(n.replace(".", ""));
    const projected = data.months.map(row => row.forecast_closing_cash);
    const plan = selected.months.map(row => row.closing_cash);
    const values = [...plan,...projected].map(cents);
    const low = values.reduce((a,b) => a < b ? a : b,0n);
    const high = values.reduce((a,b) => a > b ? a : b,0n);
    const y = n => Number((high - n) * 1000n / (high - low || 1n));
    const zero = y(0n);
    function shape(tag, attrs) {
      const node = document.createElementNS("http://www.w3.org/2000/svg",tag);
      for (const [k,v] of Object.entries(attrs)) node.setAttribute(k,v);
      return node;
    }
    const plot = shape("svg",{viewBox:"0 -10 1200 1020",preserveAspectRatio:"none","aria-hidden":"true"});
    plot.append(shape("rect",{x:0,y:zero-5,width:1200,height:10,fill:"#65857c"}));
    function focus(i) {
      Array.from($("chartMonths").children).forEach((btn,j) => btn.setAttribute("aria-pressed",j === i));
      display("trendValue",months[i] + " · план " + money(plan[i]) + " грн · прогноз " + money(projected[i]) + " грн");
    }
    months.forEach((name,i) => {
      [plan[i],projected[i]].forEach((v,j) => {
        const height = y(cents(v));
        plot.append(shape("rect",{x:i*100 + 18 + j*35,y:Math.min(height,zero),width:29,
          height:Math.abs(height-zero),fill:j ? "#086956" : "#97bdb6"}));
      });
      const b = element("button", String(i+1).padStart(2,"0"));
      b.type = "button";
      b.setAttribute("aria-label",name);
      b.onclick = () => focus(i);
      $("chartMonths").append(b);
    });
    $("plot").replaceChildren(plot);
    focus(11);
  }
  function showAnalysis(data) {
    analysis = data;
    display("analysisTitle",describe(selected));
    display("asOf","По " + months[data.through-1].toLowerCase() + " включно · звірено " + day(data.as_of));
    const t = data.totals;
    cards("forecastKpi", [["План продажів за період",t.sales.plan_to_date],
      ["Фактичні продажі",t.sales.actual],["Прогноз продажів за рік",t.sales.forecast],
      ["Залишок на кінець року",data.forecast_closing_cash]]);
    warn("warnings",data.warnings,data.forecast_deficit_months);
    table("forecast","Порівняння за період та прогноз на рік",
      ["Показник","План періоду","Факт","Відхилення","Зміна, %","План року","Прогноз року"],
      indicators.map(k => {
        const r = t[k];
        return [labels[k],money(r.plan_to_date),money(r.actual),money(r.variance),percent(r.variance_pct),
                money(r.plan),money(r.forecast)];
      }),true);
    cashTrend(data);
    breakdown();
    display("sourceCount","Рядки розрахунку за проводками · " + data.sources.length);
    show("records", data.sources.length > 0);
    if (data.sources.length) {
      table("sources","Джерела факту",["Дата","Запис","Рядки","Показник","Рахунки","Сума, грн"],
        data.sources.map(s => [day(s.entry_date), "№" + s.journal_entry_id +
          (s.reversal_of_id ? " · сторно №" + s.reversal_of_id : ""), s.journal_line_ids.join(", "),
          labels[s.metric],s.account_codes.join(", "),money(s.amount)]));
    }
    show("comparison",true);
    $("comparison").scrollIntoView();
  }
  $("through").onchange = clearAnalysis;
  $("compareForm").onsubmit = event => {
    event.preventDefault();
    run(async () => {
      clearAnalysis();
      const through = Number(value("through"));
      check(selected && through);
      const data = await api(route() + "/plans/" + selected.id + "/analysis",{through});
      check(data.through === through);
      showAnalysis(data);
      return data.warnings.length ? "Зверніть увагу на попередження у звіті." : "Дані звірено із записами журналу.";
    });
  };
})();

(() => {
  "use strict";
  const $ = id => document.getElementById(id);
  const show = (id, on) => { $(id).hidden = !on; };
  const display = (id, text) => { $(id).textContent = text; };
  const value = id => $(id).value.trim();
  const day = iso => iso.split("-").reverse().join(".");
  const period = data => day(data.start) + " – " + day(data.end);
  const label = center => center.code + " · " + center.name;
  const money = n => n == null ? "—" : String(n).replace(/\B(?=(\d{3})+(?!\d))/g, " ").replace(".", ",");
  const percent = n => n == null ? "—" : money(n) + " %";
  const categories = {
    revenue:"Чиста виручка", cogs:"Собівартість реалізації", gross_profit:"Валовий прибуток",
    other_operating_income:"Інші операційні доходи", administrative:"Адміністративні витрати",
    selling:"Витрати на збут", other_operating_expenses:"Інші операційні витрати",
    operating_profit:"Операційний результат", other_income:"Інші доходи", other_expenses:"Інші витрати",
    profit_before_tax:"Результат до оподаткування", profit_tax:"Витрати з податку на прибуток",
    net_profit:"Чистий результат", variable:"Змінні витрати", fixed:"Постійні витрати",
    unclassified:"Витрати без класифікації", indirect:"Непрямі витрати у складі операційних",
    contribution:"Маржинальний дохід"
  };
  const costs = new Set(["cogs","administrative","selling","other_operating_expenses"]);
  const methods = {direct:"Пряме віднесення", weights:"За вагами", revenue:"За виручкою",
                   direct_cost:"За прямими витратами"};
  let token = "", companyId, state, controller, pending, preview, sourceLines = [];
  const route = () => "/companies/" + companyId + "/management";
  const active = () => state.centers.filter(c => c.active);
  class Problem extends Error {}
  function check(condition, message = "Оновіть дані підприємства й повторіть дію.") {
    if (!condition) throw new Problem(message);
  }
  function note(message = "", error = false) {
    display("notice", message);
    $("notice").classList.toggle("error", error);
  }
  function element(tag, text, cls) {
    const node = document.createElement(tag);
    if (text != null) node.textContent = text;
    if (cls) node.className = cls;
    return node;
  }
  function cell(tr, text, numeric = false) {
    const td = element("td", text, numeric ? "num" : "");
    if (numeric && String(text).startsWith("-")) td.classList.add("negative");
    tr.append(td);
    return td;
  }
  function field(input, enabled, required = true) {
    input.disabled = input.parentElement.hidden = !enabled;
    input.required = enabled && required;
  }
  function clearSales() {
    show("salesPanel", false);
    for (const id of ["products","customers","salesWarnings"]) display(id, "");
  }
  function invalidate() {
    clearSales();
    preview = null;
    for (const id of ["results","saveForm","sales","departmentDetails"]) show(id, false);
    $("entryDetails").open = false;
    $("saveForm").reset();
    field($("reportReason"), false);
    for (const id of ["reportState","readiness","reportMeta","warnings","metrics","totals",
                      "centerRows","departmentRows","entries","saveNote"]) display(id, "");
  }
  function clearCalculation() {
    invalidate();
    sourceLines = [];
    show("rules", false);
    show("clearRules", false);
    display("ruleList", "");
    display("ruleHint", "");
    display("calculate", "Розрахувати звіт");
  }
  function clearCompany() {
    companyId = state = pending = null;
    clearCalculation();
    show("companyArea", false);
    show("historyArea", false);
    show("centerForm", false);
    $("centerPanel").open = false;
    $("centerForm").reset();
    $("calculation").reset();
    $("centerCode").readOnly = false;
    for (const id of ["history","centerEdit","centerDepartment","centerList","centerCount"]) display(id, "");
    $("refresh").disabled = !value("company");
  }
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
      invalidate();
      throw new Problem(typeof data?.detail === "string" ? data.detail : "Перевірте період та правила розподілу.");
    }
    check(response.ok && data);
    return data;
  }
  function write(path, body, previous, reason) {
    if (previous) {
      check(value(reason).length >= 3, "Вкажіть причину зміни.");
      body.replaces_id = previous.id;
      body.reason = value(reason);
    }
    const facts = JSON.stringify([route(), path, body]);
    if (pending?.facts !== facts) {
      const key = Array.from(crypto.getRandomValues(new Uint8Array(16)),
        byte => byte.toString(16).padStart(2, "0")).join("");
      pending = {facts, key};
    }
    return api(route() + path, {...body, request_key:pending.key});
  }
  function editCenter() {
    const prev = state.centers.find(row => row.id === Number(value("centerEdit")));
    $("centerCode").readOnly = !!prev;
    $("centerCode").value = prev?.code ?? "";
    $("centerName").value = prev?.name ?? "";
    $("centerKind").value = prev?.kind ?? "profit";
    $("centerDepartment").value = prev?.department?.id ?? "";
    $("centerActive").checked = prev?.active ?? true;
    $("centerActive").disabled = !prev;
    field($("centerReason"), !!prev);
    $("centerReason").value = "";
    display("saveCenter", prev ? "Зберегти нову версію центру" : "Зберегти центр");
  }
  function directory() {
    display("centerCount", "· чинних " + active().length);
    display("centerList", "");
    show("deptHeading", state.can_departments);
    show("centerForm", state.can_configure);
    $("centerEdit").replaceChildren(new Option("Новий центр", ""));
    $("centerDepartment").replaceChildren(new Option("Без підрозділу", ""));
    field($("centerDepartment"), state.can_departments, false);
    if (state.can_departments) {
      for (const dept of state.departments) $("centerDepartment").add(new Option(label(dept), dept.id));
    }
    for (const row of state.centers) {
      const tr = element("tr");
      cell(tr, row.code);
      cell(tr, row.name);
      cell(tr, row.kind === "profit" ? "Прибуток" : "Витрати");
      if (state.can_departments) cell(tr, row.department ? label(row.department) :
        row.linked ? "Потрібна перевірка" : "Без підрозділу");
      cell(tr, (row.active ? "Чинний" : "Неактивний") + " · версія " + row.revision);
      $("centerList").append(tr);
      if (state.can_configure && (state.can_departments || !row.linked))
        $("centerEdit").add(new Option(label(row), row.id));
    }
    editCenter();
  }
  function history() {
    $("history").replaceChildren();
    for (const h of state.reports) {
      $("history").add(new Option(period(h) + " · версія " + h.revision +
        (h.include_departments ? " · підрозділи" : ""), h.id));
    }
    show("historyArea", state.reports.length > 0);
  }
  async function refresh() {
    const data = await api(route() + "/status");
    check(data.company_id === companyId && companyId === Number(value("company")));
    state = data;
    directory();
    history();
    field($("includeDepartments"), state.can_departments, false);
    if (!state.can_departments) $("includeDepartments").checked = false;
    show("companyArea", true);
  }
  async function loadCompany() {
    clearCompany();
    if (!value("company")) return;
    companyId = Number(value("company"));
    await refresh();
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
  $("logout").onclick = logout;
  window.addEventListener("pagehide", logout);
  $("company").onchange = $("refresh").onclick = () => run(loadCompany);
  $("centerEdit").onchange = editCenter;
  $("centerForm").onsubmit = event => {
    event.preventDefault();
    run(async () => {
      check(state.can_configure);
      const prior = state.centers.find(row => row.id === Number(value("centerEdit")));
      const body = {code:value("centerCode"), name:value("centerName"), kind:value("centerKind"),
                    department_id:state.can_departments && Number(value("centerDepartment")) || null,
                    active:$("centerActive").checked};
      check(!prior?.linked || state.can_departments);
      await write("/centers", body, prior, "centerReason");
      clearCalculation();
      await refresh();
      return "Центр збережено. Розрахуйте звіт за потрібний період.";
    });
  };

  function rulesChanged() {
    invalidate();
    note();
    show("clearRules", $("ruleList").childElementCount > 0);
    for (const [i, rule] of Array.from($("ruleList").children).entries())
      rule.querySelector("legend").textContent = "Правило " + (i + 1);
  }
  function addRule(saved) {
    const row = $("ruleTemplate").content.firstElementChild.cloneNode(true);
    const get = cls => row.querySelector("." + cls);
    const {scope, source, behavior, method, target, shares} = Object.fromEntries(
      ["scope","source","behavior","method","target","shares"].map(name => [name, get(name)]));
    function setupSources() {
      const byAccount = scope.value === "account";
      const available = new Map();
      const ids = new Set(sourceLines.map(line => line.journal_line_id));
      for (const line of sourceLines) {
        if (!byAccount && ids.has(line.original_line_id)) continue;
        const key = byAccount ? line.account_id : line.journal_line_id;
        const desc = byAccount ? line.account_code + " · " + categories[line.category] :
          "№" + line.journal_line_id + " · " + day(line.entry_date) + " · " + line.account_code +
          " · " + money(line.amount) + " грн";
        available.set(key, desc);
      }
      source.replaceChildren(new Option(byAccount ? "Оберіть рахунок" : "Оберіть рядок журналу", ""));
      for (const [id, desc] of available) source.add(new Option(desc, id));
      setupMethod();
    }
    function setupMethod() {
      const key = scope.value === "account" ? "account_id" : "journal_line_id";
      const line = sourceLines.find(l => l[key] === Number(source.value));
      const operating = costs.has(line?.category);
      field(behavior, operating);
      behavior.value = "";
      method.value = "direct";
      for (const option of method.options) option.disabled = !operating && option.value !== "direct";
      const allowed = active().filter(c => line?.kind !== "income" || c.kind === "profit");
      target.replaceChildren(new Option(allowed.length ? "Оберіть центр" : "Немає відповідного центру", ""));
      shares.replaceChildren();
      for (const center of allowed) {
        target.add(new Option(label(center), center.id));
        if (!operating) continue;
        const item = element("div", null, "share");
        item.dataset.center = String(center.id);
        const title = element("label", null, "check");
        const box = element("input");
        box.type = "checkbox";
        title.append(box, label(center));
        const weight = element("input", null, "weight");
        weight.type = "number";
        weight.min = "1";
        weight.max = "1000000000";
        weight.step = "1";
        weight.placeholder = "Вага";
        weight.setAttribute("aria-label", "Вага · " + center.code);
        box.onchange = setupTargets;
        item.append(title, weight);
        shares.append(item);
      }
      setupTargets();
    }
    function setupTargets() {
      const direct = method.value === "direct";
      field(target, direct);
      shares.hidden = direct;
      for (const item of shares.children) {
        const weight = item.querySelector(".weight");
        const checked = item.querySelector("input[type=checkbox]").checked;
        weight.hidden = weight.disabled = method.value !== "weights" || !checked;
        weight.required = !weight.disabled;
      }
      get("basis").textContent = {
        direct:"Для доходу потрібен центр прибутку.",
        weights:"Оберіть хоча б два центри. Вкажіть цілі ваги, наприклад 3 і 2.",
        revenue:"Оберіть хоча б два центри з прямою виручкою. Базу визначить ERP.",
        direct_cost:"Оберіть хоча б два центри. База — їхні прямі операційні витрати."
      }[method.value];
    }
    scope.onchange = setupSources;
    source.onchange = setupMethod;
    method.onchange = setupTargets;
    get("removeRule").onclick = () => { row.remove(); rulesChanged(); };
    if (saved?.journal_line_id) scope.value = "line";
    setupSources();
    if (saved) {
      source.value = String(saved.account_id ?? saved.journal_line_id);
      setupMethod();
      behavior.value = saved.behavior || "";
      method.value = saved.method;
      if (saved.method === "direct") target.value = saved.targets[0].center_id;
      else {
        const weights = new Map(saved.targets.map(t => [t.center_id, t.weight]));
        for (const item of shares.children) {
          const key = Number(item.dataset.center);
          item.querySelector("input[type=checkbox]").checked = weights.has(key);
          item.querySelector(".weight").value = weights.get(key) ?? "";
        }
      }
      setupTargets();
    }
    $("ruleList").append(row);
    return row;
  }
  function readRule(row) {
    const selection = name => row.querySelector("." + name).value;
    const method = selection("method");
    const direct = method === "direct";
    const targets = direct ? [{center_id:Number(selection("target"))}] :
      Array.from(row.querySelectorAll(".share")).filter(item => item.querySelector("input[type=checkbox]").checked)
        .map(item => ({center_id:Number(item.dataset.center),
                       weight:method === "weights" ? Number(item.querySelector(".weight").value) : null}));
    check(direct || targets.length > 1, "Оберіть щонайменше два центри для розподілу.");
    const key = selection("scope") === "account" ? "account_id" : "journal_line_id";
    return {[key]:Number(selection("source")), behavior:selection("behavior") || null, method, targets};
  }
  $("addRule").onclick = () => {
    const row = addRule();
    rulesChanged();
    row.querySelector(".source").focus();
  };
  $("clearRules").onclick = () => {
    display("ruleList", "");
    rulesChanged();
  };
  for (const id of ["start", "end"]) $(id).oninput = () => { clearCalculation(); note(); };
  $("includeDepartments").onchange = () => { invalidate(); note(); };
  $("ruleList").oninput = $("ruleList").onchange = rulesChanged;
  function showRules(data, restore) {
    sourceLines = data.lines;
    const hasCenters = active().length > 0;
    show("rules", sourceLines.length > 0);
    $("addRule").disabled = !hasCenters;
    display("ruleHint", hasCenters ?
      "Правило для окремого рядка має перевагу над правилом рахунку. Сторно в межах періоду повторить розподіл оригіналу." :
      "Спочатку додайте чинні центри відповідальності або зверніться до адміністратора.");
    if (restore) {
      display("ruleList", "");
      for (const rule of data.input.assignments) addRule(rule);
    }
    show("clearRules", $("ruleList").childElementCount > 0);
    display("calculate", "Перерахувати звіт");
  }
  const sourceNames = {
    payroll_calculation_id:"Зарплата", payroll_disbursement_id:"Виплата зарплати",
    payroll_advance_id:"Аванс", payroll_deduction_result_id:"Утримання",
    tax_invoice_correction_line_id:"Рядок розрахунку коригування",
    document_id:"Документ", payment_id:"Платіж", payment_settlement_allocation_id:"Розподіл платежу",
    tax_recognition_event_id:"Нарахування ПДВ", sales_recognition_event_id:"Продаж",
    vat_advance_bridge_event_id:"Залік ПДВ з авансу", input_vat_fulfillment_bridge_event_id:"Залік вхідного ПДВ",
    supplier_advance_clearing_event_id:"Залік авансу постачальнику",
    customer_advance_clearing_event_id:"Залік авансу покупця",
    sales_return_recognition_event_id:"Повернення покупця",
    purchase_value_correction_fifo_impact_event_id:"Уточнення вартості за ФІФО",
    purchase_value_correction_ma_replay_event_id:"Перерахунок середньої вартості",
    sales_return_cost_restoration_event_id:"Відновлення собівартості",
    purchase_return_recognition_event_id:"Повернення постачальнику",
    purchase_return_vat_adjustment_event_id:"ПДВ при поверненні постачальнику",
    purchase_return_input_vat_credit_correction_event_id:"Коригування кредиту при поверненні",
    purchase_value_correction_vat_adjustment_event_id:"Коригування ПДВ за закупівлею",
    purchase_value_correction_input_vat_credit_correction_event_id:"Коригування кредиту за закупівлею",
    fixed_asset_commissioning_id:"Введення ОЗ", fixed_asset_depreciation_id:"Амортизація ОЗ",
    fixed_asset_disposal_id:"Вибуття ОЗ", fixed_asset_repair_improvement_id:"Ремонт або поліпшення ОЗ",
    fixed_asset_revaluation_impairment_id:"Переоцінка або зменшення корисності ОЗ",
    accounting_rule_id:"Правило проведення"
  };

  function renderEntries(data) {
    const centers = new Map(data.centers.filter(c => c.center).map(c => [c.center.id, label(c.center)]));
    for (const line of data.lines) {
      const row = element("tr");
      const date = cell(row, day(line.entry_date));
      date.append(element("small", "Запис №" + line.journal_entry_id + " · рядок №" + line.journal_line_id));
      if (line.reversal_of_id) date.append(element("small", "Сторно запису №" + line.reversal_of_id));
      const source = cell(row, line.account_code + " · " + categories[line.category]);
      for (const [type,id] of Object.entries(line.sources))
        source.append(element("small", (sourceNames[type] || "Джерело") + " №" + id));
      cell(row, money(line.amount), true);
      const behavior = {fixed:"Постійні", variable:"Змінні"}[line.behavior];
      const parts = cell(row, [methods[line.method], behavior].filter(Boolean).join(" · "));
      for (const part of line.parts) {
        const basis = part.basis == null ? "" : line.method === "weights" ? " · вага " + part.basis :
          " · база " + money(part.basis);
        parts.append(element("small", (centers.get(part.center_id) || "Без центру") + " — " + money(part.amount) + basis));
      }
      $("entries").append(row);
    }
  }
  function breakdown(id, data, key, missing) {
    for (const item of data) {
      const row = element("tr");
      cell(row, item[key] ? label(item[key]) : missing);
      for (const k of ["revenue","variable","fixed","indirect","contribution","net_profit"])
        cell(row, money(item.totals[k]), true);
      $(id).append(row);
    }
  }
  function renderTotals(values) {
    const main = ["revenue","gross_profit","contribution","net_profit"];
    for (const key of main) {
      const card = element("div", categories[key], "metric");
      const total = money(values[key]);
      card.append(element("strong", total, total.startsWith("-") ? "negative" : ""));
      card.append(key === "revenue" ? "грн" : percent(values[key + "_pct"]));
      $("metrics").append(card);
    }
    for (const [key, name] of Object.entries(categories)) {
      if (key === "variable") {
        const title = element("tr");
        const heading = element("th", "Аналіз операційних витрат і маржі");
        heading.colSpan = 3;
        title.append(heading);
        $("totals").append(title);
      }
      const row = element("tr", null, main.includes(key) || key === "operating_profit" ? "emphasis" : "");
      cell(row, name);
      cell(row, money(values[key]), true);
      cell(row, key + "_pct" in values ? percent(values[key + "_pct"]) : "", true);
      $("totals").append(row);
    }
  }
  function previousReport(input) {
    return state.reports.filter(entry => entry.start === input.start && entry.end === input.end)
      .sort((a,b) => b.revision - a.revision)[0];
  }
  function verifyReport(data) {
    check(data.company_id === companyId && companyId === Number(value("company")) &&
      data.reconciled && data.version === "management-v1" && /^[0-9a-f]{64}$/.test(data.digest));
    check(!data.input.include_departments || state.can_departments);
  }
  function render(data, saved = null) {
    invalidate();
    verifyReport(data);
    display("reportState", saved ? "Збережений звіт · версія " + saved.revision : "Звіт за період");
    display("readiness", data.complete ? "Розподіл звірено" : "Попередній розрахунок");
    $("readiness").classList.toggle("pending", !data.complete);
    display("reportMeta", data.company_name + " · " + period(data.input) + " · записів " + data.entry_count +
      " · рядків " + data.lines.length + (saved?.reason ? " · " + saved.reason : ""));
    for (const issue of data.warnings) $("warnings").append(element("li", issue));
    renderTotals(data.totals);
    breakdown("centerRows", data.centers, "center", "Без центру");
    show("departmentDetails", data.input.include_departments);
    if (data.input.include_departments)
      breakdown("departmentRows", data.departments, "department", "Без підрозділу");
    renderEntries(data);
    show("results", true);
    if (saved) return;
    preview = data;
    show("sales", state.can_sales && data.lines.some(l => ["revenue","cogs"].includes(l.category)));
    if (state.can_save && data.complete) {
      const prev = previousReport(data.input);
      field($("reportReason"), !!prev);
      display("saveNote", prev ?
        "За цей період є версія " + prev.revision + ". Після збереження попередні суми залишаться в історії." :
        "Збережіть перевірений звіт в історії підприємства.");
      display("saveReport", prev ? "Зберегти нову версію" : "Зберегти звіт");
      show("saveForm", true);
    }
  }
  async function calculate(spec, restore = false) {
    invalidate();
    const data = await api(route() + "/preview", spec);
    verifyReport(data);
    check(data.input.start === spec.start && data.input.end === spec.end &&
      data.input.include_departments === spec.include_departments);
    showRules(data, restore);
    render(data);
    return data.complete ? "Розрахунок звірено з Головною книгою." : "Перевірте зауваження до звіту.";
  }
  $("calculation").onsubmit = event => {
    event.preventDefault();
    run(() => {
      const start = value("start"), end = value("end");
      check(start && end && start <= end, "Перевірте початок і кінець періоду.");
      return calculate({start, end, include_departments:$("includeDepartments").checked,
        assignments:Array.from($("ruleList").children, readRule)});
    });
  };
  function review() {
    check(preview, "Спочатку перерахуйте звіт.");
    return {report:preview.input, expected_digest:preview.digest};
  }
  $("sales").onclick = () => run(async () => {
    check(state.can_sales);
    clearSales();
    const sales = await api(route() + "/sales", review());
    const links = new Map(sales.sources.map(row => [row.journal_line_id,row]));
    for (const warning of sales.warnings) $("salesWarnings").append(element("li", warning));
    for (const group of ["products","customers"]) {
      for (const item of sales[group]) {
        const tr = element("tr");
        const name = cell(tr, item.name + (item.id ? " · №" + item.id : ""));
        const detail = element("details");
        detail.append(element("summary", "Рядків " + item.line_ids.length));
        for (const id of item.line_ids) {
          const ref = links.get(id);
          detail.append(element("small", "Рядок №" + id + (ref?.invoice_id ? " · рахунок №" + ref.invoice_id : "") +
            (ref?.document_id ? " · документ №" + ref.document_id : "")));
        }
        name.append(detail);
        for (const key of ["revenue","cost","gross_profit"]) cell(tr, money(item[key]), true);
        cell(tr, percent(item.margin_pct), true);
        $(group).append(tr);
      }
    }
    show("salesPanel", true);
    return "Продажі звірено з поточним розрахунком.";
  });
  $("saveForm").onsubmit = event => {
    event.preventDefault();
    run(async () => {
      check(state.can_save && preview?.complete);
      const saved = await write("/reports", review(), previousReport(preview.input), "reportReason");
      check(saved.report?.digest === preview.digest);
      clearCalculation();
      await refresh();
      $("history").value = saved.id;
      render(saved.report, saved);
      return "Звіт збережено. Версія " + saved.revision + ".";
    });
  };
  async function openSaved(reuse) {
    const id = Number(value("history"));
    const chosen = state.reports.find(row => row.id === id);
    check(chosen);
    clearCalculation();
    const saved = await api(route() + "/reports/" + id);
    verifyReport(saved.report);
    const spec = saved.report.input;
    check(saved.id === id && spec.start === chosen.start && spec.end === chosen.end);
    $("start").value = spec.start;
    $("end").value = spec.end;
    $("includeDepartments").checked = spec.include_departments;
    if (reuse) return calculate(spec, true);
    render(saved.report, saved);
    return "Відкрито збережені суми. Для перерахунку натисніть «Застосувати правила».";
  }
  $("openReport").onclick = () => run(() => openSaved(false));
  $("reuseReport").onclick = () => run(() => openSaved(true));
})();

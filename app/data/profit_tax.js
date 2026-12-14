(() => {
  "use strict";
  const $ = id => document.getElementById(id);
  const show = (id, on) => { $(id).hidden = !on; };
  const display = (id, value) => { $(id).textContent = value; };
  const value = id => $(id).value.trim();
  const day = iso => iso.split("-").reverse().join(".");
  const money = amount => String(amount).replace(/\B(?=(\d{3})+(?!\d))/g, " ").replace(".", ",");
  const periodNames = {"2026-03-31":"I квартал", "2026-06-30":"Півріччя",
    "2026-09-30":"Дев’ять місяців", "2026-12-31":"Рік"};
  const labels = [
    ["01","Дохід"], ["02","Фінансовий результат до оподаткування"],
    ["03","Податкові різниці"], ["04","Об’єкт оподаткування"],
    ["06","Податок на прибуток"], ["17","Податок з початку року"],
    ["18","Нараховано за попередній період"], ["19","Зміна нарахування за період"],
  ];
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
  let token = "", companyId, state, preview, pending, controller;
  const route = () => "/companies/" + companyId + "/profit-tax";
  const draft = period => state.drafts.find(row => row.period_end === period);
  const previous = () => draft(state.profile.periods[$("period").selectedIndex - 1]);
  class Problem extends Error {}
  function check(condition, message = "Перевірте підприємство та оновіть дані.") {
    if (!condition) throw new Problem(message);
  }
  function note(message = "", error = false) {
    display("notice", message);
    $("notice").classList.toggle("error", error);
  }
  function requireField(id, on) {
    const input = $(id);
    input.parentElement.hidden = input.disabled = !on;
    input.required = on;
    if (!on) input.value = "";
  }
  function invalidate() {
    preview = null;
    show("reconcile", false);
    display("reconciliation", "");
    show("preview", false);
    show("save", false);
    $("save").reset();
    $("detail").open = false;
    for (const id of ["heading","totals","lineCount","lines","indicators","saveNote"]) display(id, "");
  }
  function clearCompany() {
    state = companyId = pending = null;
    invalidate();
    for (const id of ["settings","profile","calculation","edit","openDraft"]) show(id, false);
    for (const id of ["profile","calculation"]) $(id).reset();
    clearAsset();
    for (const id of ["summary","frequency","period","differences","priorDraft"]) display(id, "");
    $("refresh").disabled = !$("company").value;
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
        "Відповідь не отримано. Оновіть дані та перевірте останню версію.", true);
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
      method: body ? "POST" : "GET", signal, cache:"no-store", credentials:"omit",
      redirect:"error", referrerPolicy:"no-referrer",
      headers:{...(token ? {Authorization:"Bearer " + token} : {}),
               ...(body ? {"Content-Type":"application/json"} : {})},
      body: body ? JSON.stringify(body) : undefined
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
    if (response.status === 409) {
      invalidate();
      throw new Problem(typeof data?.detail === "string" ? data.detail : "Змінилась основа розрахунку. Оновіть дані.");
    }
    if (response.status === 422) throw new Problem("Перевірте суми, документи й унікальність їхніх рядків.");
    check(response.ok && data, "Не вдалося підтвердити операцію. Оновіть дані.");
    return data;
  }
  function write(path, body, last, reason) {
    if (last) {
      check(value(reason).length >= 3, "Вкажіть причину зміни.");
      body.replaces_id = last.id;
      body.reason = value(reason);
    }
    // A retry after a lost response must carry the same key and identical facts.
    const facts = JSON.stringify([route(), path, body]);
    if (pending?.facts !== facts) {
      const key = Array.from(crypto.getRandomValues(new Uint8Array(16)),
        byte => byte.toString(16).padStart(2, "0")).join("");
      pending = {facts, key};
    }
    return api(route() + path, {...body, request_key:pending.key});
  }
  function editProfile(on) {
    const profile = state.profile;
    invalidate();
    clearAsset();
    $("profile").reset();
    show("profile", on);
    show("edit", !on && profile && state.can_configure);
    show("calculation", !on && profile);
    if (!on && profile) modeChanged();
    show("cancel", !!profile);
    requireField("profileReason", !!profile);
    if (on && profile) {
      $("priorIncome").value = profile.prior_income.replace(".", ",");
      $("profileSource").value = profile.source;
    }
  }
  async function loadCompany() {
    clearCompany();
    if (!value("company")) return;
    companyId = Number(value("company"));
    const data = await api(route() + "/status");
    const profile = data.profile;
    check(!profile || profile.company_id === companyId);
    state = data;
    show("settings", true);
    display("frequency", profile ? (profile.frequency === "annual" ? "Щороку" : "Щокварталу") : "Без параметрів");
    display("summary", profile ?
      "Дохід за 2025 рік " + money(profile.prior_income) + " грн · " + profile.source + " · версія " + profile.revision :
      state.can_configure ? "Для визначення періодичності вкажіть дані за попередній рік." :
        "Зверніться до працівника з правом змінювати параметри підприємства.");
    if (profile) {
      for (const end of profile.periods) $("period").add(new Option(periodNames[end] + " · " + day(end), end));
      $("period").value = profile.periods.find(end => draft(end)?.profile_id !== profile.id) || profile.periods.at(-1);
      choosePeriod();
    }
    editProfile(!profile && state.can_configure);
  }
  $("login").onsubmit = event => {
    event.preventDefault();
    run(async () => {
      const {email, password} = $("login").elements;
      const body = {email:email.value.trim(), password:password.value};
      password.value = "";
      token = "";
      const result = await api("/auth/login", body);
      check(result.access_token, "Не вдалося відкрити сеанс.");
      token = result.access_token;
      const companies = await api("/companies/");
      $("login").reset();
      $("company").replaceChildren(new Option(companies.length ? "Оберіть підприємство" : "Немає доступних підприємств",""));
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
  $("edit").onclick = () => editProfile(true);
  $("cancel").onclick = () => editProfile(false);
  $("profile").onsubmit = event => {
    event.preventDefault();
    run(async () => {
      check(state.can_configure && $("standard").checked, "Підтвердьте режим оподаткування.");
      const saved = await write("/profiles", {
        regime:"standard_resident", tax_year:2026, prior_income:value("priorIncome").replace(",", "."),
        source:value("profileSource")
      }, state.profile, "profileReason");
      check(saved.company_id === companyId);
      await loadCompany();
      return "Параметри збережено. Версія " + saved.revision + ".";
    });
  };
  function changed() {
    invalidate();
    $("checked").checked = false;
    note();
  }
  function clearAsset() {
    $("asset").reset();
    $("assetArea").open = false;
    show("assetArea", false);
    display("assetPeriod", "");
    display("assetResult", "");
  }
  $("asset").oninput = () => {
    display("assetResult", "");
    changed();
  };
  $("asset").onsubmit = event => {
    event.preventDefault();
    run(async () => {
      display("assetResult", "");
      changed();
      const body = {
        profile_id:state.profile.id, end:value("period"), asset_id:Number(value("assetId")),
        tax_group:Number(value("assetGroup")), source:value("assetSource"),
        business_use:$("businessUse").checked, no_special_rules:$("ordinary").checked
      };
      check(value("mode") === "all" && body.asset_id <= 2147483647, "Перевірте групу та номер картки.");
      const a = await api(route() + "/depreciation", body);
      check(a.company_id === companyId && a.asset_id === body.asset_id && a.end === body.end &&
        a.tax_group === body.tax_group);
      display("assetResult", "ОЗ №" + a.asset_id + " · Бухгалтерська амортизація " +
        money(a.book_depreciation) + " грн (+), податкова " + money(a.tax_depreciation) +
        " грн (−). Чиста різниця " + money(a.difference) +
        " грн. Перенесіть суми збільшення і зменшення вручну після звірки загальних сум. " +
        "Чисту різницю окремо не додавайте. Автоматичного перенесення немає.");
    });
  };
  function modeChanged() {
    const waived = value("mode") === "waiver";
    show("assetArea", value("mode") === "all");
    display("assetPeriod", "З початку 2026 року до " + day(value("period")) + " включно.");
    requireField("waiverSource", waived);
    for (const select of $("differences").querySelectorAll("select")) {
      for (const item of select.options) {
        if (["increase","decrease"].includes(item.value)) {
          item.disabled = waived;
          if (waived && item.selected) select.value = "";
        }
      }
    }
    display("differenceNote", waived ?
      "Зафіксуйте рішення за рік та перевірте обов’язкові винятки. Вкажіть суми у цілих гривнях." :
      "Вкажіть кожну суму в цілих гривнях з початку року разом з її підставою. Якщо різниць немає, залиште перелік порожнім.");
  }
  function previousNote() {
    const prior = previous(), last = draft(value("period"));
    const needsPrior = $("period").selectedIndex > 0;
    const valid = !needsPrior || prior?.profile_id === state.profile.id;
    const history = last ? "Чернетка №" + last.id + " · версія " + last.revision + ". " : "";
    display("priorDraft", history + (!valid ? "Спочатку збережіть попередній період з поточними параметрами." :
      needsPrior ? "Попередній період враховано за чернеткою №" + prior.id + "." : ""));
    $("calculate").disabled = !valid;
    show("openDraft", last?.profile_id === state.profile.id);
  }
  function choosePeriod() {
    changed();
    clearAsset();
    $("differences").replaceChildren();
    $("addDifference").disabled = false;
    $("mode").value = "";
    $("mode").querySelector('[value="waiver"]').disabled = value("period") !== "2026-12-31";
    modeChanged();
    previousNote();
  }
  function addDifference(data) {
    changed();
    const row = $("difference").content.firstElementChild.cloneNode(true);
    if (data) {
      for (const field of row.querySelectorAll("input,select")) field.value = data[field.name];
    }
    row.querySelector("button").onclick = () => {
      row.remove();
      $("addDifference").disabled = false;
      changed();
    };
    $("differences").append(row);
    $("addDifference").disabled = $("differences").childElementCount >= 250;
    modeChanged();
    if (!data) row.querySelector("select").focus();
  }
  $("calculation").oninput = event => {
    if (event.target === $("checked")) invalidate();
    else changed();
  };
  $("period").onchange = choosePeriod;
  $("mode").onchange = () => { changed(); clearAsset(); modeChanged(); };
  $("addDifference").onclick = () => addDifference();
  function calculation() {
    const adjustments = Array.from($("differences").children, row => {
      const item = {};
      for (const field of row.querySelectorAll("input,select")) item[field.name] = field.value.trim();
      item.amount = Number(item.amount);
      check(Number.isSafeInteger(item.amount) && item.amount > 0, "Вкажіть додатну цілу суму в межах точності форми.");
      return item;
    });
    const waived = value("mode") === "waiver";
    return {
      profile_id:state.profile.id, period_end:value("period"),
      differences_mode:value("mode"), waiver_source:waived ? value("waiverSource") : null,
      adjustments, differences_checked:$("checked").checked, previous_draft_id:previous()?.id ?? null
    };
  }
  function row(target, values) {
    const line = $(target).insertRow();
    for (const text of values) line.insertCell().textContent = text;
  }
  function verify(view) {
    const p = view.payload;
    check(p.company_id === companyId && p.profile_id === state.profile.id &&
      p.period_end === value("period") && p.kind === "internal" && p.official_generation === "BLOCKED");
    return p;
  }
  function render(view, facts) {
    const p = verify(view);
    invalidate();
    const last = draft(p.period_end);
    const saved = last?.digest === view.digest;
    show("reconcile", saved);
    display("heading", "Внутрішня чернетка · " + periodNames[p.period_end] + " 2026");
    display("totals", p.company_name + " · Дохід " + money(p.income) + " грн · Витрати " +
      money(p.expenses) + " грн · Результат до оподаткування " + money(p.result.financial_result) + " грн");
    for (const [code, label] of labels) row("indicators", [code, label, money(p.indicators[code])]);
    show("negative", p.indicators["19"].startsWith("-"));
    display("lineCount", "Проводки Головної книги (" + p.lines.length + ")");
    for (const item of p.lines) {
      const refs = Object.entries(item.sources).map(([name,id]) => (sourceNames[name] || name) + " №" + id);
      if (item.reversal_of_id) refs.push("Сторно №" + item.reversal_of_id);
      row("lines", [day(item.entry_date), item.journal_entry_id + " / " + item.line_no,
        item.account_code, item.kind === "income" ? "Дохід" : "Витрати",
        refs.join(", ") || "Журнал", money(item.amount)]);
    }
    requireField("reason", !!last && !saved);
    show("save", !!facts && state.can_save && !saved);
    display("saveDraft", last ? "Зберегти виправлення" : "Зберегти чернетку");
    display("saveNote", !facts ? "Збережена версія " + view.revision +
      ". Для актуалізації перевірте різниці та повторіть розрахунок." :
      saved ? "Розрахунок уже збережено. Версія " + last.revision + "." :
      state.can_save ? "" : "Для збереження чернетки потрібне право погодження проводок.");
    if (facts && state.can_save && !saved) preview = {facts, digest:view.digest, last};
    show("preview", true);
    $("preview").scrollIntoView({block:"start"});
  }
  $("openDraft").onclick = () => run(async () => {
    invalidate();
    const last = draft(value("period"));
    const view = await api(route() + "/drafts/" + last.id);
    const facts = verify(view).input;
    check(view.id === last.id && view.digest === last.digest);
    check(facts.adjustments.every(item => Number.isSafeInteger(item.amount)),
      "Сума різниці перевищує точність форми. Виправлення через форму недоступне.");
    choosePeriod();
    $("mode").value = facts.differences_mode;
    modeChanged();
    $("waiverSource").value = facts.waiver_source || "";
    facts.adjustments.forEach(addDifference);
    render(view);
  });
  $("reconcile").onclick = () => run(async () => {
    display("reconciliation", "");
    const last = draft(value("period"));
    check(last && !$("reconcile").hidden);
    const data = await api(route() + "/drafts/" + last.id + "/reconciliation");
    check(data.draft_id === last.id && ["matched", "review"].includes(data.status));
    const ids = data.journal_ids.map(id => "№" + id).join(", ");
    display("reconciliation", (data.status === "matched" ? "Суми збігаються. " : "Потрібна перевірка. ") +
      "Податок від початку року " + money(data.expected) + " грн. Нараховано в книзі " +
      money(data.recorded) + " грн. Різниця " + money(data.difference) + " грн. " +
      (ids ? "Проводки " + ids + ". " : "Проводок нарахування немає. ") +
      "Звірка не створює проводок. Сплату перевіряйте окремо.");
  });
  $("calculation").onsubmit = event => {
    event.preventDefault();
    run(async () => {
      invalidate();
      const facts = calculation();
      const view = await api(route() + "/preview", facts);
      check(JSON.stringify(facts) === JSON.stringify(calculation()), "Дані змінилися. Повторіть розрахунок.");
      render(view, facts);
    });
  };
  $("save").onsubmit = event => {
    event.preventDefault();
    run(async () => {
      check(state.can_save && preview && JSON.stringify(preview.facts) === JSON.stringify(calculation()),
        "Дані змінилися. Повторіть розрахунок.");
      const {facts, digest, last} = preview;
      const saved = await write("/drafts", {calculation:facts, expected_digest:digest}, last, "reason");
      const p = verify(saved);
      check(saved.digest === digest);
      state.drafts.unshift({id:saved.id, period_end:p.period_end, profile_id:p.profile_id,
        revision:saved.revision, digest:saved.digest});
      pending = null;
      previousNote();
      render(saved, facts);
      return "Збережено чернетку №" + saved.id + " · версія " + saved.revision + ".";
    });
  };
})();

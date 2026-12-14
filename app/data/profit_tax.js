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
  let token = "", companyId, state, preview, pending, controller, reportURL, posting;
  let xmlReport, xmlURL;
  const assets = new Map();
  const legacyKinds = {increase:"Збільшення", decrease:"Зменшення", "140.6":"Пункт 140.6"};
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
  function clearReport() {
    xmlReport = null;
    resetXml();
    $("xmlArea").open = false;
    show("xmlArea", false);
    show("reportArea", false);
    if (reportURL) URL.revokeObjectURL(reportURL);
    reportURL = null;
    for (const attr of ["href","download"]) $("downloadReport").removeAttribute(attr);
    display("reportSummary", "");
    display("reportRows", "");
  }
  function clearPosting() {
    posting = null;
    show("posting", false);
    $("posting").reset();
    for (const id of ["reconciliation","postingPlan","postingNote"]) display(id, "");
  }
  function invalidate() {
    preview = null;
    show("report", false);
    show("reconcile", false);
    clearReport();
    clearPosting();
    show("preview", false);
    show("save", false);
    $("save").reset();
    $("detail").open = false;
    for (const id of ["am","ri","incomplete"]) show(id, false);
    for (const id of ["heading","totals","lineCount","lines","indicators","saveNote",
                      "amRows","amTransfer","riRows","riTransfer"]) display(id, "");
  }
  function clearCompany() {
    state = companyId = pending = null;
    invalidate();
    for (const id of ["settings","profile","calculationArea","edit","openDraft","legacy"]) show(id, false);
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
  async function api(path, body, zip = false) {
    const {signal} = controller;
    const response = await fetch("/api/v1" + path, {
      method: body ? "POST" : "GET", signal, cache:"no-store", credentials:"omit",
      redirect:"error", referrerPolicy:"no-referrer",
      headers:{...(token ? {Authorization:"Bearer " + token} : {}),
               ...(body ? {"Content-Type":"application/json"} : {})},
      body: body ? JSON.stringify(body) : undefined
    });
    if (zip && response.ok) {
      const version = response.headers.get("X-ERP-Schema-Version");
      check(response.headers.get("Content-Type")?.split(";")[0] === "application/zip" &&
        response.headers.get("X-ERP-XML-Validation") === "PASS" &&
        response.headers.get("X-ERP-Filing-Status") === "BLOCKED" && ["29","30"].includes(version),
        "Не підтверджено перевірку XML. Повторіть формування.");
      const bytes = await response.arrayBuffer();
      const hash = new Uint8Array(await crypto.subtle.digest("SHA-256", bytes));
      const digest = Array.from(hash, byte => byte.toString(16).padStart(2, "0")).join("");
      if (signal.aborted) throw new Problem();
      check(bytes.byteLength && response.headers.get("X-ERP-Package-SHA256") === digest,
        "Контрольна сума архіву не збігається. Повторіть формування.");
      return {bytes, version};
    }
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
    if (response.status === 422) throw new Problem(zip ?
      "Перевірте реквізити, підписантів і послідовність подання." :
      "Перевірте суми, документи й унікальність їхніх рядків.");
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
    $("profile").reset();
    show("profile", on);
    show("edit", !on && profile && state.can_configure);
    show("calculationArea", !on && profile);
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
    assets.clear();
    updateAssetChoices();
    $("assetList").replaceChildren();
    show("selectedAssets", false);
    $("assetArea").open = false;
    show("assetArea", false);
    display("assetPeriod", "");
    display("assetResult", "");
  }
  function selectAsset(item) {
    check(value("mode") === "all" && item.business_use && item.no_special_rules &&
      !assets.has(item.asset_id), "Перевірте склад основних засобів.");
    assets.set(item.asset_id, item);
    const line = document.createElement("div"), label = document.createElement("span");
    const remove = document.createElement("button");
    line.className = "row";
    label.className = "grow";
    label.textContent = "ОЗ №" + item.asset_id + " · група " + item.tax_group + " · " + item.source;
    remove.type = "button";
    remove.textContent = "Прибрати ОЗ №" + item.asset_id;
    remove.onclick = () => {
      changed();
      assets.delete(item.asset_id);
      line.remove();
      show("selectedAssets", assets.size > 0);
      display("assetResult", "");
      updateAssetChoices();
    };
    line.append(label, remove);
    $("assetList").append(line);
    show("selectedAssets", true);
  }
  function updateAssetChoices(parent = $("differences")) {
    for (const select of parent.querySelectorAll('[name="asset_id"]')) {
      const current = select.value;
      select.replaceChildren(new Option(assets.size ? "Оберіть картку" : "Спочатку додайте ОЗ", ""));
      for (const item of assets.values()) select.add(new Option("ОЗ №" + item.asset_id + " · " + item.source, item.asset_id));
      if (assets.has(Number(current))) select.value = current;
    }
  }
  $("clearAsset").onclick = () => {
    $("asset").reset();
    display("assetResult", "");
    changed();
  };
  $("asset").oninput = () => {
    display("assetResult", "");
    changed();
  };
  $("asset").onsubmit = event => {
    event.preventDefault();
    run(async () => {
      display("assetResult", "");
      changed();
      const item = {
        asset_id:Number(value("assetId")),
        tax_group:Number(value("assetGroup")), source:value("assetSource"),
        business_use:$("businessUse").checked, no_special_rules:$("ordinary").checked
      };
      check(!assets.has(item.asset_id), "Цю картку вже додано до розрахунку.");
      const body = {profile_id:state.profile.id, end:value("period"), ...item};
      check(value("mode") === "all" && body.asset_id <= 2147483647, "Перевірте групу та номер картки.");
      const a = await api(route() + "/depreciation", body);
      check(a.company_id === companyId && a.asset_id === body.asset_id && a.end === body.end &&
        a.tax_group === body.tax_group);
      selectAsset(item);
      updateAssetChoices();
      $("asset").reset();
      display("assetResult", "Додано ОЗ №" + a.asset_id + " · Бухгалтерська амортизація " +
        money(a.book_depreciation) + " грн (+), податкова " + money(a.tax_depreciation) +
        " грн (−). Чиста різниця " + money(a.difference) + " грн до округлення підсумків.");
    });
  };
  function modeChanged() {
    const waived = value("mode") === "waiver";
    show("assetArea", value("mode") === "all");
    display("assetPeriod", "З початку 2026 року до " + day(value("period")) + " включно.");
    requireField("waiverSource", waived);
    for (const select of $("differences").querySelectorAll('[name="kind"]')) {
      for (const item of select.options) {
        if (item.value.startsWith("provision_") || item.value === "140.6.3") {
          item.disabled = waived;
          if (waived && item.selected) select.value = "";
        }
      }
      differenceFields(select.closest("fieldset"));
    }
    updateLegacy();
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
    pending = null;
    $("differences").replaceChildren();
    $("addDifference").disabled = false;
    $("mode").value = "";
    $("mode").querySelector('[value="waiver"]').disabled = value("period") !== "2026-12-31";
    modeChanged();
    previousNote();
  }
  function differenceFields(row) {
    const kind = row.elements.kind.value, help = row.querySelector("small");
    const grant = kind === "140.5.16", depreciation = kind === "140.6.3";
    for (const [field, needed] of [[row.elements.grant_limit, grant], [row.elements.asset_id, depreciation]]) {
      field.disabled = field.parentElement.hidden = !needed;
      field.required = needed;
      if (!needed) field.value = "";
    }
    let text = "";
    if (kind.startsWith("provision_")) {
      text = "За пп. 139.1.1–139.1.2 виключіть забезпечення відпусток, оплати праці, відповідного ЄСВ та сумнівних боргів.";
      if (kind === "provision_reduce") text += " У рядку 2.2.1.1 зазначте лише суму, що збільшила фінансовий результат.";
    } else if (kind === "140.4.8") {
      text = "Вкажіть суму отриманого бюджетного гранту, включену в дохід звітного періоду.";
    } else if (grant) {
      text = "У полі «Документ» вкажіть договір бюджетного гранту. На весь договір діє один ліміт, навіть якщо внесено кілька рядків.";
    } else if (kind === "140.6.1") {
      text = "Лише для операції з ознаками надання неправомірної вигоди службовій особі. Виключіть бухгалтерську амортизацію, яку вже враховано в рядку 1.1.1.";
    } else if (depreciation) {
      text = "Оберіть лише ОЗ, залучений до операції за п. 140.6 про неправомірну вигоду. Перевірте суму за цим об’єктом у складі рядка 1.2.1.";
    }
    if (grant || kind === "140.4.8") {
      text += " Перевірте відповідність допомоги визначенню бюджетного гранту в пп. 14.1.277-1 ПКУ та наявність надавача у переліку за постановою КМУ № 867 на відповідну дату.";
    }
    help.textContent = text;
    help.hidden = !text;
  }
  function updateLegacy() {
    show("legacy", Array.from($("differences").children).some(row =>
      Object.hasOwn(legacyKinds, row.elements.kind.value) ||
      (row.dataset.missingLimit && row.elements.kind.value === "140.5.16" && !row.elements.grant_limit.value)));
  }
  function addDifference(data) {
    changed();
    const row = $("difference").content.firstElementChild.cloneNode(true);
    $("differences").append(row);
    updateAssetChoices(row);
    if (data) {
      if (Object.hasOwn(legacyKinds, data.kind)) {
        const old = new Option(legacyKinds[data.kind] + " · уточніть вид", data.kind);
        old.disabled = true;
        row.elements.kind.add(old);
      }
      if (data.kind === "140.5.16" && !data.grant_limit) row.dataset.missingLimit = "1";
      for (const field of row.querySelectorAll("input,select")) field.value = data[field.name] ?? "";
    }
    row.elements.kind.onchange = () => { differenceFields(row); updateLegacy(); };
    row.elements.grant_limit.oninput = updateLegacy;
    row.querySelector("button").onclick = () => {
      row.remove();
      $("addDifference").disabled = false;
      updateLegacy();
      changed();
    };
    $("addDifference").disabled = $("differences").childElementCount >= 250;
    modeChanged();
    if (!data) row.querySelector("select").focus();
  }
  $("calculation").oninput = event => {
    if (event.target === $("checked")) invalidate();
    else changed();
  };
  $("period").onchange = choosePeriod;
  $("waiverSource").oninput = changed;
  $("mode").onchange = () => { changed(); clearAsset(); modeChanged(); };
  $("addDifference").onclick = () => addDifference();
  function calculation() {
    check(!value("assetId") && !value("assetGroup") && !value("assetSource") &&
      !$("businessUse").checked && !$("ordinary").checked,
      "Спочатку перевірте й додайте картку ОЗ або очистіть поля картки.");
    const adjustments = Array.from($("differences").children, row => {
      const item = {};
      for (const field of row.querySelectorAll("input,select")) {
        if (!field.disabled) item[field.name] = field.value.trim();
      }
      check(!Object.hasOwn(legacyKinds, item.kind), "Уточніть вид різниці з попередньої версії.");
      for (const key of ["amount","grant_limit","asset_id"]) {
        if (!(key in item)) continue;
        item[key] = Number(item[key]);
        check(Number.isSafeInteger(item[key]) && item[key] > 0, "Перевірте суму, ліміт та номер картки.");
      }
      return item;
    });
    const waived = value("mode") === "waiver";
    return {
      profile_id:state.profile.id, period_end:value("period"),
      differences_mode:value("mode"), waiver_source:waived ? value("waiverSource") : null,
      adjustments, assets:waived ? [] : Array.from(assets.values()),
      differences_checked:$("checked").checked, previous_draft_id:previous()?.id ?? null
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
    show("report", saved && p.rules === "UA-standard-2026-v2" && p.ri?.complete === true);
    show("reconcile", saved);
    display("heading", "Внутрішня чернетка · " + periodNames[p.period_end] + " 2026");
    display("totals", p.company_name + " · Дохід " + money(p.income) + " грн · Витрати " +
      money(p.expenses) + " грн · Результат до оподаткування " + money(p.result.financial_result) + " грн");
    for (const [code, label] of labels) row("indicators", [code, label, money(p.indicators[code])]);
    if (p.am?.rows.length) {
      show("am", true);
      for (const group of [...p.am.rows, p.am.a17]) {
        row("amRows", [group.code, money(group.opening), money(group.closing), money(group.tax)]);
      }
      display("amTransfer", "Бухгалтерська амортизація " + money(p.am.book_total) +
        " грн збільшує результат у рядку 1.1.1 РІ. Податкова амортизація " +
        money(p.am.tax_total) + " грн зменшує його в рядку 1.2.1 РІ.");
    }
    if (p.ri) {
      show("ri", true);
      for (const item of p.ri.rows) {
        row("riRows", [item.code, item.side === "increase" ? "Збільшення" : "Зменшення", money(item.amount)]);
      }
      display("riTransfer", "Збільшення " + money(p.ri.increase) + " грн − зменшення " +
        money(p.ri.decrease) + " грн = " + money(p.ri.net) + " грн. Перенесено до рядка 03.");
    }
    show("incomplete", p.ri ? !p.ri.complete : p.input.adjustments.length > 0);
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
    check(facts.adjustments.every(item => Number.isSafeInteger(item.amount) &&
      (item.grant_limit == null || Number.isSafeInteger(item.grant_limit))),
      "Сума різниці перевищує точність форми. Виправлення через форму недоступне.");
    choosePeriod();
    $("mode").value = facts.differences_mode;
    modeChanged();
    $("waiverSource").value = facts.waiver_source || "";
    for (const item of facts.assets || []) selectAsset(item);
    facts.adjustments.forEach(addDifference);
    render(view);
  });
  $("report").onclick = () => run(async () => {
    clearReport();
    const last = draft(value("period"));
    check(last && !$("report").hidden);
    const data = await api(route() + "/drafts/" + last.id + "/report");
    check(data.company_id === companyId && data.period_end === last.period_end &&
      data.draft_id === last.id && data.revision === last.revision && data.digest === last.digest &&
      data.kind === "internal" && data.official_generation === "BLOCKED" &&
      data.rules === "UA-standard-2026-v2" && data.ri?.complete && /^[0-9a-f]{64}$/.test(data.report_digest));
    const sections = {main:"Основна частина", RI:"РІ", AM:"АМ"};
    const fields = {amount:"сума", opening:"на початок", closing:"на кінець", tax:"податкова амортизація"};
    const cell = amount => amount == null ? "—" : money(amount);
    let summary = data.company_name + " · " + day(data.period_end) + " · версія " + data.revision + ". ";
    if (data.previous) {
      summary += "Порівняння з версією " + data.previous.revision + ". " + (data.reason || "") + " ";
      if (data.compared_sections?.length === 1) summary += "Порівняно лише основну частину. ";
      summary += data.changes.length ? "Знак «—» означає відсутній рядок." : "Суми не змінилися.";
    } else summary += "Перша збережена версія.";
    display("reportSummary", summary);
    for (const change of data.changes) {
      row("reportRows", [sections[change.section] + " · " + change.code + " · " + fields[change.field],
        cell(change.previous), cell(change.current), cell(change.delta)]);
    }
    show("reportTable", data.changes.length > 0);
    reportURL = URL.createObjectURL(new Blob([JSON.stringify(data, null, 2)], {type:"application/json"}));
    $("downloadReport").href = reportURL;
    $("downloadReport").download = "profit-internal-" + companyId + "-" + data.period_end + "-v" + data.revision + ".json";
    show("reportArea", true);
    if (state.can_save) {
      xmlReport = {id:last.id, digest:last.digest, report_digest:data.report_digest};
      show("xmlArea", true);
    }
  });
  function clearXmlResult() {
    if (xmlURL) URL.revokeObjectURL(xmlURL);
    xmlURL = null;
    for (const attr of ["href","download"]) $("downloadXml").removeAttribute(attr);
    show("downloadXml", false);
    display("xmlResult", "");
  }
  function xmlType() {
    const status = value("xmlStatus");
    const amended = status === "replacement" || status === "correction";
    $("xmlSequence").readOnly = !amended;
    $("xmlSequence").min = amended ? "1" : "0";
    $("xmlSequence").value = amended ? "" : "0";
    $("xmlPrior").replaceChildren();
    $("xmlReceipt").value = "";
    requireField("xmlPrior", amended);
    requireField("xmlReceipt", amended);
    $("xmlRelief").checked = false;
    $("xmlRelief").disabled = $("xmlRelief").parentElement.hidden = status !== "correction";
    if (amended) {
      const last = draft(value("period"));
      const earlier = state.drafts.filter(item => item.period_end === last.period_end && item.revision < last.revision);
      $("xmlPrior").add(new Option(earlier.length ? "Оберіть за квитанцією" : "Немає попередніх версій", ""));
      for (const item of earlier) {
        $("xmlPrior").add(new Option("Чернетка №" + item.id + " · версія " + item.revision, item.id));
      }
    }
    display("xmlSequenceNote", amended ?
      "Збережіть номер документа з прийнятої декларації. Номер повторного подання визначайте за історією подань до ДПС. Вибір чернетки не засвідчує її прийняття." :
      "Звірте нумерацію з фактичними поданнями за той самий період.");
  }
  function resetXml() {
    clearXmlResult();
    $("xmlForm").reset();
    xmlType();
  }
  $("xmlStatus").onchange = xmlType;
  $("resetXml").onclick = resetXml;
  $("xmlForm").oninput = event => {
    clearXmlResult();
    if (event.target !== $("xmlConfirmed")) $("xmlConfirmed").checked = false;
  };
  $("xmlForm").onsubmit = event => {
    event.preventDefault();
    run(async () => {
      clearXmlResult();
      const last = draft(value("period"));
      check(state.can_save && xmlReport && xmlReport.id === last?.id &&
        xmlReport.digest === last.digest && !$("xmlArea").hidden, "Повторно відкрийте звіт.");
      const body = Object.fromEntries(Array.from(new FormData($("xmlForm")),
        ([key,item]) => [key, item.trim() || null]));
      check(!!body.accountant === !!body.accountant_tax_id,
        "Вкажіть і ім’я, і РНОКПП бухгалтера або залиште обидва поля порожніми.");
      check($("xmlConfirmed").checked, "Підтвердьте реквізити та підстави подання.");
      body.report_digest = xmlReport.report_digest;
      body.number = Number(body.number);
      body.sequence = Number(body.sequence);
      body.accepted_draft_id = body.accepted_draft_id ? Number(body.accepted_draft_id) : null;
      body.receipt = body.receipt || null;
      body.confirmed = true;
      body.relief_confirmed = body.status === "correction" && $("xmlRelief").checked;
      const result = await api(route() + "/drafts/" + last.id + "/xml", body, true);
      xmlURL = URL.createObjectURL(new Blob([result.bytes], {type:"application/zip"}));
      $("downloadXml").href = xmlURL;
      $("downloadXml").download = "profit-tax-" + last.period_end.slice(0,7) + "-" + last.id + ".zip";
      show("downloadXml", true);
      display("xmlResult", "XML перевірено за схемами версії " + result.version +
        ". Контрольна сума архіву збігається. Файли містять персональні дані. Збережіть архів з обмеженим доступом.");
    });
  };
  $("reconcile").onclick = () => run(async () => {
    clearPosting();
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
    display("postingNote", data.posting_note || "");
    if (data.can_post !== true || $("report").hidden) return;
    const prior = data.prior_posting_id;
    check((prior === null || Number.isSafeInteger(prior) && prior > 0) && typeof data.amount === "string");
    posting = {id:last.id, digest:last.digest, prior};
    const plan = (prior ? "Сторнувати проводку за нарахуванням №" + prior + " за її наявності. " : "") +
      "Сума нового нарахування за період до " + day(last.period_end) + " — " + money(data.amount) + " грн.";
    display("postingPlan", plan);
    display("postDraft", prior ? "Сторнувати й провести виправлення" : "Провести нарахування");
    show("posting", true);
  });
  $("posting").onsubmit = event => {
    event.preventDefault();
    run(async () => {
      const last = draft(value("period"));
      check(posting && !$("posting").hidden && posting.id === last?.id && posting.digest === last.digest,
        "Повторіть звірку перед проведенням.");
      const source = value("postingSource");
      check($("confirmed").checked && source.length >= 3, "Підтвердьте нарахування та вкажіть реквізити довідки.");
      if (!confirm($("company").selectedOptions[0].textContent + "\n" + $("postingPlan").textContent +
        "\nДовідка " + source + "\nПідтвердити зміни в журналі?")) return;
      const result = await write("/drafts/" + last.id + "/post", {
        expected_digest:last.digest, prior_posting_id:posting.prior, source, confirmed:true
      });
      check(result.draft_id === last.id);
      pending = null;
      clearPosting();
      display("reconciliation", "Нарахування №" + result.id + " · " + money(result.amount) + " грн." +
        (result.reversal_id ? " Сторно №" + result.reversal_id + "." : "") +
        (result.journal_id ? " Проводка №" + result.journal_id + "." : ""));
      return "Операцію збережено. Для перевірки оновіть звірку.";
    });
  };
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

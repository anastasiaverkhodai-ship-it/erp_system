(() => {
  "use strict";
  const $ = id => document.getElementById(id);
  const show = (id, on) => { $(id).hidden = !on; };
  const display = (id, value) => { $(id).textContent = value; };
  const control = (form, key) => $(form).elements.namedItem(key);
  const companyForm = $("companyForm"), employeeForm = $("employeeForm"), recordForm = $("recordForm");
  const field = name => control("recordForm", name);
  const selected = (list, id) => list.find(item => String(item.id) === $(id).value);
  let token = "", companies = [], employees = [], contracts = [], access = {}, tab = "";
  let controller, busy = false, dirty = false, epoch = 0, lastKind = "contract";
  let company, employee;
  const route = () => "/companies/" + company.id;
  const can = code => !!company && access.permissions?.[company.id]?.includes(code);
  const canEdit = () => can("employees.manage") && can("employees.read");
  const allowChange = () => !dirty || confirm("Залишити форму без збереження змін?");
  const selectItem = (el, items, describe, choice, placeholder) => {
    el.replaceChildren(...items.map(item => new Option(describe(item), String(item.id))));
    if (placeholder) el.prepend(new Option(placeholder, ""));
    el.value = String(choice ?? "");
  };
  class Problem extends Error {}
  function check(condition, message) { if (!condition) throw new Problem(message); }
  function note(message = "", error = false) {
    display("notice", message);
    $("notice").classList.toggle("error", error);
  }
  function clearPerson() {
    employee = undefined;
    contracts = [];
    $("kind").value = lastKind = "contract";
    employeeForm.reset();
    recordForm.reset();
    $("records").replaceChildren();
    field("contract_id").replaceChildren();
    display("employeeTitle", "Картка працівника");
    show("recordArea", false);
    show("chooseNote", true);
    dirty = false;
  }
  function clearCompany() {
    clearPerson();
    company = undefined;
    companies = [];
    employees = [];
    access = {};
    companyForm.reset();
    $("company").replaceChildren();
    $("employee").replaceChildren();
    for (const id of ["reportLink", "reviewLink"]) $(id).removeAttribute("href");
    show("reports", false);
    display("accessNote", "");
    tab = "";
  }
  function logout() {
    epoch++;
    controller?.abort();
    token = "";
    clearCompany();
    $("login").reset();
    $("login").inert = $("workspace").inert = busy = false;
    show("workspace", false);
    show("logout", false);
    show("login", true);
    note();
  }
  async function run(task) {
    if (busy) return;
    const turn = epoch;
    controller = new AbortController();
    $("login").inert = $("workspace").inert = busy = true;
    note("Обробляємо запит…");
    try {
      const result = await task(turn);
      if (epoch === turn) note(result);
    } catch (error) {
      if (epoch === turn) {
        note(error instanceof Problem ? error.message :
          "Відповідь не отримано. Перевірте збережені записи перед повторною спробою.", true);
      }
    } finally {
      if (epoch === turn) $("login").inert = $("workspace").inert = busy = false;
    }
  }
  async function api(path, body, method = "POST") {
    const turn = epoch;
    const response = await fetch("/api/v1" + path, {
      method: body ? method : "GET", signal: controller.signal, credentials: "omit",
      cache: "no-store", redirect: "error", referrerPolicy: "no-referrer",
      headers: {...(token ? {Authorization:"Bearer " + token} : {}),
        ...(body ? {"Content-Type":"application/json"} : {})},
      body: body ? JSON.stringify(body) : undefined
    });
    if (turn !== epoch) throw new Problem();
    if (!response.ok) {
      if (response.status === 401 && token) {
        logout();
        note("Сеанс закінчився. Увійдіть знову.", true);
        throw new Problem();
      }
      if (response.status === 403 && token) {
        logout();
        note("Бракує прав. Перевірте доступ до підприємства й увійдіть знову.", true);
        throw new Problem();
      }
      if (path === "/auth/login") throw new Problem("Перевірте пошту та пароль.");
      if (response.status === 422) {
        const failure = await response.json().catch(() => ({}));
        const loc = failure.detail?.[0]?.loc?.at(-1);
        const reason = {payment_iban:"Перевірте український IBAN та його контрольні цифри.",
          employee_number:"Перевірте табельний номер.", edrpou:"Код ЄДРПОУ має містити вісім цифр.",
          amount:"Перевірте суму ставки.", recent_service_months:"Перевірте стаж за останні 12 місяців."};
        throw new Problem(Object.hasOwn(reason,loc) ? reason[loc] : "Перевірте обов’язкові поля, дати й повноту документів.");
      }
      throw new Problem(({404:"Запис недоступний у цьому підприємстві.",
        409:"Не вдалося зберегти. Перевірте дублікати, дати та підстави для зміни.",
        413:"Завеликий файл. Виберіть менший документ."})[response.status] ||
        "Не вдалося підтвердити операцію. Перевірте збережені записи.");
    }
    const result = await response.json();
    if (turn !== epoch) throw new Problem();
    return result;
  }
  function fill(form, values) {
    form.reset();
    for (const element of form.querySelectorAll("input[name]")) element.value = values?.[element.name] ?? "";
    dirty = false;
  }
  function values(form) {
    const result = {};
    for (const [name, raw] of new FormData(form)) {
      if (typeof raw !== "string") continue;
      const clean = raw.trim();
      check(!form.elements.namedItem(name).required || clean, "Заповніть всі обов’язкові поля.");
      result[name] = clean || null;
    }
    return result;
  }
  function changes(data, old) {
    if (!old) return data;
    const patch = Object.fromEntries(Object.entries(data).filter(([name, value]) => value !== old[name]));
    check(Object.keys(patch).length, "Змін для збереження немає.");
    return patch;
  }
  function section(next) {
    tab = next;
    for (const button of $("sections").children) {
      button.setAttribute("aria-pressed", String(button.dataset.tab === tab));
      button.hidden = button.dataset.tab !== "details" && !can("employees.read");
    }
    show("details", tab === "details");
    show("personArea", tab === "people" || tab === "papers");
    show("people", tab === "people" && (!!employee || canEdit()));
    show("papers", tab === "papers");
    show("sections", !!company);
    const canReview = can("mapping_review.read") || can("mapping_review.policy");
    show("reports", !!company && (canEdit() || canReview));
    show("reportLink", canEdit());
    show("reviewLink", canReview);
    if (company) {
      $("reportLink").href = "/api/v1" + route() + "/payroll-annexes/panel#monthReview";
      $("reviewLink").href = "/api/v1" + route() + "/payroll-mapping-review/panel";
    }
    show("newEmployee", canEdit());
    show("saveEmployee", canEdit());
    show("toPapers", !!employee && canEdit());
    employeeForm.querySelector("fieldset").disabled = !canEdit();
    recordForm.hidden = $("kind").parentElement.hidden = !canEdit();
    const update = company ? can("companies.update") : access.can_create;
    companyForm.querySelector("fieldset").disabled = !update;
    show("saveCompany", update);
    show("newNote", !company);
    show("newCompany", !!company && access.can_create);
    show("cancelCompany", !company && companies.length);
    display("companyHeading", company ? "Реквізити підприємства" : "Нове підприємство");
    display("saveCompany", company ? "Зберегти реквізити" : "Створити підприємство");
    display("accessNote", !company && !access.can_create ?
      "Немає доступних підприємств. Адміністратор може призначити доступ до підприємства." :
      (company && !can("employees.read") ? "Кадрові дані недоступні для цієї ролі." :
      (company && tab === "details" && !update ? "Реквізити доступні лише для перегляду." :
      (tab !== "details" && !canEdit() ? "Кадрові дані доступні лише для перегляду." : ""))));
    dirty = false;
  }
  async function loadCompanies(id, creating = false) {
    clearCompany();
    section("");
    const [available, rights] = await Promise.all([api("/companies/"), api("/payroll-setup/access")]);
    companies = available;
    access = rights;
    const chosen = creating ? "" : id ?? companies[0]?.id;
    selectItem($("company"), companies, item => item.name + (item.edrpou ? " · " + item.edrpou : ""),
      chosen, creating || !companies.length ? (access.can_create ? "Нове підприємство" : "Немає підприємств") : "");
    company = selected(companies, "company");
    fill(companyForm, company);
    section(company || rights.can_create ? "details" : "");
    if (id) check(company, "Підприємство недоступне. Перевірте доступ.");
  }
  async function loadEmployees(id, fresh = false) {
    clearPerson();
    employees = [];
    $("employee").replaceChildren();
    const list = await api(route() + "/employees");
    check(list.every(item => item.company_id === company.id), "Помилка підприємства.");
    employees = list;
    const chosen = fresh ? "" : id ?? employees[0]?.id;
    selectItem($("employee"), employees, e => [e.employee_number, e.last_name, e.first_name, e.middle_name]
      .filter(Boolean).join(" "), chosen, fresh || !employees.length ? (canEdit() ? "Новий працівник" : "Немає записів") : "");
    employee = selected(employees, "employee");
    fill(employeeForm, employee);
    display("employeeTitle", employee ? "Картка працівника" : "Новий працівник");
    show("recordArea", !!employee);
    show("chooseNote", !employee);
    if (id) check(employee, "Працівник недоступний у цьому підприємстві.");
  }
  function recordType() {
    const kind = $("kind").value;
    for (const id of ["contract", "hire", "rate", "insurance", "psp"]) show(id, id === kind);
    show("contractLabel", ["hire", "rate"].includes(kind));
    show("previousEmployer", field("document_kind").value === "previous_employer_psp_at_dismissal");
    show("fileBlock", field("source_kind").value === "uploaded_copy");
    show("archiveBlock", field("source_kind").value === "paper_archive");
    for (const item of recordForm.querySelectorAll("input,select")) item.disabled = !!item.closest("[hidden]");
  }
  const localDate = value => value.split("-").reverse().join(".");
  async function loadRecords() {
    recordForm.reset();
    $("records").replaceChildren();
    show("recordArea", false);
    if (!employee) return;
    const pid = employee.id;
    const [docs, agreements, rates] = await Promise.all([
      api("/payroll-setup" + route() + "/employees/" + pid + "/records"),
      api(route() + "/employment-contracts?employee_id=" + pid),
      api(route() + "/salary-rates?employee_id=" + pid)
    ]);
    check(docs.company_id === company.id && docs.employee_id === pid &&
      agreements.every(c => c.employee_id === pid && c.company_id === company.id) &&
      rates.every(r => r.company_id === company.id && agreements.some(c => c.id === r.employment_contract_id)),
      "Перевірте відповідність працівника та договорів.");
    contracts = agreements.filter(c => c.status === "active");
    const title = c => "№ " + c.contract_number + " від " + localDate(c.start_date);
    selectItem(field("contract_id"), contracts, title, contracts.length === 1 ? contracts[0].id : "",
      contracts.length === 1 ? "" : contracts.length ? "Оберіть договір" : "Спочатку додайте договір");
    const events = await Promise.all(agreements.map(c => api(route() + "/employment-contracts/" + c.id + "/events")));
    const rows = [];
    for (const [i,c] of agreements.entries()) {
      rows.push("Договір " + title(c));
      for (const e of events[i]) if (e.event_type === "hire")
        rows.push("Наказ про прийняття № " + e.order_number + " від " + localDate(e.order_date));
    }
    const uah = new Intl.NumberFormat("uk-UA", {minimumFractionDigits:2, maximumFractionDigits:2});
    for (const r of rates) rows.push((r.rate_type === "monthly" ? "Оклад " : "Погодинна ставка ") +
      uah.format(r.amount) + " " + r.currency_code + " з " + localDate(r.effective_from));
    for (const d of docs.documents) rows.push("ПСП · " + d.internal_registration_id + " · отримано " + localDate(d.received_on));
    for (const d of docs.insurance) rows.push("Стаж на " + localDate(d.case_start) + " · " +
      ({pending:"очікує перевірки",verified:"перевірено",rejected:"відхилено",approved:"погоджено"}[d.status] || "зареєстровано"));
    if (!rows.length) rows.push("Записів для цього працівника ще немає.");
    for (const label of rows) {
      const li = document.createElement("li"); li.textContent = label;
      $("records").append(li);
    }
    show("recordArea", true);
    recordType();
    dirty = false;
  }
  async function openPerson(next, id, fresh) {
    section("");
    await loadEmployees(id, fresh);
    section(next);
    if (next === "papers") await loadRecords();
  }
  $("login").onsubmit = event => {
    event.preventDefault();
    run(async () => {
      const credentials = {email:control("login","email").value.trim(),password:control("login","password").value};
      control("login","password").value = "";
      const result = await api("/auth/login", credentials);
      check(result.access_token, "Не вдалося відкрити сеанс.");
      token = result.access_token;
      await loadCompanies();
      show("login",false); show("workspace",true); show("logout",true);
    });
  };
  $("logout").onclick = logout;
  window.addEventListener("pagehide", logout);
  $("company").onchange = () => {
    if (!allowChange()) { $("company").value = company?.id ?? ""; return; }
    const id = Number($("company").value);
    run(() => loadCompanies(id || undefined, !id));
  };
  $("newCompany").onclick = () => { if (allowChange()) run(() => loadCompanies(undefined,true)); };
  $("cancelCompany").onclick = () => { if (allowChange()) run(() => loadCompanies()); };
  $("newEmployee").onclick = () => { if (allowChange()) run(() => openPerson("people",undefined,true)); };
  $("employee").onchange = () => {
    if (!allowChange()) { $("employee").value = employee?.id ?? ""; return; }
    const id = Number($("employee").value);
    run(() => openPerson(id ? tab : "people",id || undefined,!id));
  };
  function navigate(next) {
    if (next === tab || !allowChange()) return;
    run(async () => {
      if (next === "details") await loadCompanies(company.id);
      else await openPerson(next, employee?.id);
    });
  }
  for (const button of $("sections").children) button.onclick = () => navigate(button.dataset.tab);
  $("toPapers").onclick = () => navigate("papers");
  $("kind").onchange = () => {
    if (!allowChange()) { $("kind").value = lastKind; return; }
    lastKind = $("kind").value;
    note();
    recordForm.reset();
    if (contracts.length === 1) field("contract_id").value = String(contracts[0].id);
    recordType(); dirty = false;
  };
  field("source_kind").onchange = () => {
    field("copy").value = field("archive_reference").value = "";
    recordType();
  };
  field("document_kind").onchange = recordType;
  for (const form of [employeeForm,companyForm,recordForm]) form.oninput = () => { dirty = true; };
  companyForm.onsubmit = event => {
    event.preventDefault();
    run(async () => {
      const data = values(companyForm);
      data.salary_payment_day = Number(data.salary_payment_day);
      const body = changes(data,company);
      if (!confirm(company ? "Зберегти зміни реквізитів підприємства?" : "Створити підприємство та стандартний план рахунків?")) return;
      const saved = await api(company ? route() : "/companies/",body,company ? "PATCH" : "POST");
      await loadCompanies(saved.id);
      return "Реквізити збережено.";
    });
  };
  employeeForm.onsubmit = event => {
    event.preventDefault();
    run(async () => {
      const data = values(employeeForm);
      check(!data.birth_date || data.birth_date < data.hire_date,"Дата народження має передувати даті прийняття.");
      const body = changes(data,employee);
      if (!confirm("Зберегти картку працівника?\n" + company.name + "\n" +
        data.employee_number + " · " + data.last_name + " " + data.first_name)) return;
      const saved = await api(route()+"/employees"+(employee ? "/"+employee.id : ""),body,employee ? "PATCH" : "POST");
      await openPerson("people",saved.id);
      return "Картку працівника збережено.";
    });
  };
  async function requestKey(path, body) {
    const bytes = new TextEncoder().encode(JSON.stringify([path,body]));
    const digest = await crypto.subtle.digest("SHA-256",bytes);
    return "setup-" + Array.from(new Uint8Array(digest), b => b.toString(16).padStart(2,"0")).join("");
  }
  async function recordCommand() {
    const kind = $("kind").value, pid = employee.id;
    const data = values(recordForm);
    let path, body;
    if (kind === "contract") {
      path = route() + "/employment-contracts";
      body = {...data, employee_id:pid};
    } else if (kind === "hire" || kind === "rate") {
      const c = contracts.find(item => item.id === Number(data.contract_id));
      check(c && c.employee_id === pid, "Оберіть чинний договір працівника.");
      delete data.contract_id;
      if (kind === "hire") {
        path = route() + "/employment-contracts/" + c.id + "/events";
        body = {...data,event_type:"hire",effective_date:c.start_date};
        body.request_key = await requestKey(path,body);
      } else {
        path = route() + "/salary-rates";
        body = {...data, employment_contract_id:c.id,currency_code:"UAH",amount:data.amount.replace(",",".")};
      }
    } else if (kind === "insurance") {
      path = route() + "/payroll-insurance-evidence";
      const {evidence_date, ...facts} = data;
      body = {...facts,employee_id:pid,issued_on:evidence_date,
        service_days:Number(data.service_days),total_service_months:Number(data.total_service_months)};
      body.request_key = await requestKey(path,body);
    } else {
      path = route() + "/payroll-psp/employees/" + pid + "/documents";
      const {previous_edrpou, ...meta} = data;
      body = {data:meta};
      if (previous_edrpou) meta.subject_key = "UA:" + previous_edrpou;
      check(meta.issued_on <= meta.received_on,"Дата отримання передує даті видачі.");
      if (meta.source_kind === "uploaded_copy") {
        const file = field("copy").files[0];
        check(file && file.size > 0 && file.size <= 8*1024*1024 &&
          ["application/pdf","image/png","image/jpeg","text/plain"].includes(file.type),"Перевірте розмір та формат документа.");
        meta.content_media_type = file.type;
        const bytes = new Uint8Array(await file.arrayBuffer());
        let binary = "";
        for (let i=0;i<bytes.length;i+=16384) binary += String.fromCharCode(...bytes.subarray(i,i+16384));
        body.content_base64 = btoa(binary);
      }
      meta.request_key = await requestKey(path,body);
    }
    return {path,body};
  }
  recordForm.onsubmit = event => {
    event.preventDefault();
    run(async turn => {
      check(canEdit() && employee, "Оберіть працівника.");
      if (!confirm("Зареєструвати документ?\n" + company.name + "\n" +
        $("employee").selectedOptions[0].textContent + "\n" + $("kind").selectedOptions[0].textContent)) return;
      const {path,body} = await recordCommand();
      if (turn !== epoch) return;
      const saved = await api(path,body);
      await loadRecords();
      return "Зареєстровано в ERP. Номер запису " + saved.id + ".";
    });
  };
})();

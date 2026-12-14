(() => {
  "use strict";
  const el = id => document.getElementById(id);
  const match = location.pathname.match(/^\/api\/v1\/companies\/([1-9]\d*)\/payroll-annexes\/panel\/?$/);
  if (!match) return;
  const root = "/api/v1/companies/" + match[1];
  const value = id => el(id).value.trim();
  const text = (id, message) => { el(id).textContent = message; };
  const show = (id, yes) => { el(id).hidden = !yes; };
  const notice = message => {
    text("message", message);
    el("message").classList.remove("error");
  };
  const digest = s => /^[a-f0-9]{64}$/.test(s);
  const valid = (ok, message) => { if (!ok) throw new PanelError(message); };
  class PanelError extends Error {}
  let token = "", listing, info, preview, command, key, busy = false;
  let generation = 0;
  let headerRevision = 0;
  let reviewRevision = 0;
  let controller;
  const base = () => root + "/payroll-regulatory-reports/" + value("target") + "/annex-archive";
  const archived = () => listing?.drafts.some(row => row.id === Number(value("target")) && row.archived);
  function invalidate() {
    preview = command = key = null;
    el("save").disabled = false;
    show("review", false);
    for (const id of ["summary", "sha", "dependencies"]) text(id, "");
  }
  function clearSource() {
    invalidate();
    info = null;
    show("editor", false);
    show("retained", false);
    el("header").reset();
    el("rows").replaceChildren();
    for (const id of ["comparison", "receipt", "evidence"]) text(id, "");
    el("trusted").value = "";
  }
  function resetList() {
    clearSource();
    listing = null;
    show("drafts", false);
    el("correction").value = "";
    for (const id of ["source", "target"]) el(id).replaceChildren();
    text("listNote", "");
  }
  function logout() {
    generation++;
    if (controller) controller.abort();
    token = "";
    clearHeaderFiles();
    el("monthForm").reset();
    clearMonthReview();
    resetList();
    el("filters").reset();
    el("login").reset();
    show("workspace", false);
    show("login", true);
    notice("");
  }
  async function run(task) {
    if (busy) return;
    busy = true;
    const turn = generation;
    controller = new AbortController();
    el("workspace").inert = el("login").inert = true;
    notice("Перевіряємо дані…");
    try {
      await task();
    } catch (error) {
      if (turn === generation) {
        notice(error instanceof PanelError ? error.message :
          "Не вдалося завершити запит. Оновіть перелік і перевірте останній запис перед повторенням.");
        el("message").classList.add("error");
        el("message").focus();
      }
    } finally {
      busy = false;
      el("workspace").inert = el("login").inert = false;
    }
  }
  function act(id, task) {
    const node = el(id);
    node.addEventListener(node.tagName === "FORM" ? "submit" : "click", event => {
      event.preventDefault();
      run(task);
    });
  }
  async function api(url, payload, download = false) {
    const headers = {};
    if (token) headers.Authorization = "Bearer " + token;
    if (payload) headers["Content-Type"] = "application/json";
    const reply = await fetch(url, {method: payload ? "POST" : "GET",
      body: payload ? JSON.stringify(payload) : undefined, headers, signal:controller.signal,
      cache:"no-store", credentials:"omit", redirect:"error", referrerPolicy:"no-referrer"});
    if (reply.status === 401 && token) {
      logout();
      notice("Сеанс завершено. Увійдіть знову.");
      throw new PanelError();
    }
    const reason = {
      401:"Перевірте дані для входу.",
      403:"Обліковому запису бракує прав у цій компанії.",
      404:"Немає відповідного закритого місяця, чернетки або архіву.",
      409:"Дані неповні або змінилися. Перевірте джерела, підписантів і контрольні суми.",
      422:"Перевірте формат реквізитів, кодів і дат."
    };
    valid(reply.ok, reason[reply.status] || "ERP не підтвердила виконання операції. Оновіть перелік.");
    if (download) return reply;
    return reply.json();
  }
  function choose() {
    clearSource();
    const available = !!value("source") && !!value("target") && value("source") !== value("target");
    el("capture").disabled = !available || archived();
    el("requirements").disabled = !available;
    show("retained", !!archived());
    if (archived()) text("receipt", "Збережений документ № " + value("target") + ". Для звірки перевірте джерела й введіть початкові реквізити.");
    el("replay").disabled = true;
    text("listNote", !listing?.drafts.length ? "Спочатку створіть дві чернетки." :
      available ? "Перевірте вибрані редакції. Для нового джерела збережіть знімок." :
      "Потрібні різні чернетки для джерела й XML. За потреби створіть ще одну редакцію.");
    notice("");
  }
  function options(preferredSource, preferredTarget) {
    const source = el("source"), target = el("target");
    source.replaceChildren();
    target.replaceChildren();
    for (const row of listing.drafts) {
      const title = "Редакція " + row.revision + " · № " + row.id;
      if (!row.archived) source.add(new Option(title + (row.has_source ? " · знімок" : " · порожня"), row.id));
      if (row.archived || (!row.has_rows && !row.has_source)) target.add(new Option(title + (row.archived ? " · архів" : " · порожня"), row.id));
    }
    const selected = listing.drafts.find(row => !row.archived && row.id === preferredSource) ||
      listing.drafts.find(row => !row.archived && row.has_source) || listing.drafts.filter(row => !row.archived).at(-1);
    if (selected) source.value = selected.id;
    if (preferredTarget && preferredTarget !== Number(source.value)) target.value = preferredTarget;
    if (!target.value || target.value === source.value) {
      target.value = Array.from(target.options).find(option => option.value !== source.value)?.value || "";
    }
    el("correction").closest("label").hidden = listing.kind !== "d1";
    show("drafts", true);
    choose();
  }
  async function find(preferredSource, preferredTarget) {
    const kind = value("kind"), month = value("month");
    resetList();
    const query = new URLSearchParams({kind, month});
    listing = await api(root + "/payroll-annexes/drafts?" + query);
    valid(listing.company_id === Number(match[1]) && listing.kind === kind && listing.month === month,
      "ERP повернула інший період або форму.");
    options(preferredSource, preferredTarget);
  }
  function scope() {
    const result = {personnel_report_id:Number(value("source"))};
    if (listing.kind === "d1" && value("correction")) result.correction_snapshot_id = Number(value("correction"));
    return result;
  }
  function supplement(row) {
    const group = document.createElement("div");
    group.className = "supplement";
    const caption = document.createElement("strong");
    caption.textContent = "Рядок " + row.row_no + " · Розрахунок № " + row.payroll_calculation_id;
    group.append(caption);
    for (const category of [true, false]) {
      const label = document.createElement("label");
      label.textContent = category ? "Код категорії" : "Спеціальний стаж";
      const field = document.createElement(category ? "input" : "select");
      field.required = true;
      if (category) {
        field.pattern = "[1-9][0-9]{0,2}";
        field.inputMode = "numeric";
        field.maxLength = 3;
      } else {
        field.add(new Option("Оберіть", ""));
        field.add(new Option("Ні", "0"));
        field.add(new Option("Так", "1"));
      }
      label.append(field);
      group.append(label);
    }
    return group;
  }
  async function check(capture) {
    if (capture && !confirm("Зафіксувати джерела в чернетці № " + value("source") + "? Збережений знімок не можна замінити.")) {
      notice("Збереження скасовано.");
      return;
    }
    clearSource();
    show("retained", !!archived());
    el("replay").disabled = true;
    const result = await api(base() + (capture ? "/native/capture" : "/native/requirements"), scope());
    valid(result.draft_scope.report_id === Number(value("target")) && result.kind === listing.kind &&
      result.personnel_report_id === Number(value("source")) && digest(result.comparison_sha256),
      "Джерела не збігаються з вибраними редакціями.");
    const issues = {
      D1_PAYROLL_ALLOCATION_REQUIRED:"потрібно підтвердити розподіл бази та сум ЄСВ",
      D1_PERSONNEL_SOURCE_REQUIRED:"бракує кадрових відомостей за розрахунком",
      D5_EVENT_DATE_REQUIRED:"відсутня дата кадрової події",
      INCOMPLETE_PERSONNEL_SOURCE:"неповні кадрові документи",
      D6_DOCUMENTED_INTERVAL_REQUIRED:"перевірте період спецстажу й документований код підстави"
    };
    if (capture) {
      clearMonthReview();
      listing.drafts.find(row => row.id === Number(value("source"))).has_source = true;
      options(Number(value("source")), Number(value("target")));
    }
    valid(!result.source_blockers.length, "Формування зупинено. " +
      result.source_blockers.map(k => issues[k] || k).join(". "));
    info = result;
    show("editor", true);
    text("comparison", info.comparison_sha256);
    text("evidence", "Рядків із джерел ERP — " + info.rows.length +
      (info.kind === "d1" ? ". Підтвердьте обидві ознаки для кожного розрахунку." : ". Рядки підготовлено автоматично."));
    if (info.kind === "d1") for (const row of info.rows) el("rows").append(supplement(row));
    el("preview").hidden = !!archived();
    show("retained", !!archived());
    el("replay").disabled = !archived();
    notice(capture ? "Знімок джерел збережено." : "Джерела перевірено.");
  }
  function request() {
    valid(info && el("header").reportValidity(), "Заповніть обов’язкові реквізити.");
    const declaration = {filing_date:value("filing"), director_identity:value("directorId"),
      director_name:value("directorName")};
    if (value("accountantName") || value("accountantId")) {
      valid(value("accountantName") && value("accountantId"), "Вкажіть обидва реквізити бухгалтера.");
      declaration.accountant_identity = value("accountantId");
      declaration.accountant_name = value("accountantName");
    }
    const supplements = Array.from(el("rows").children, (group, index) => {
      const row = info.rows[index];
      return {row_no:row.row_no, row_sha256:row.row_sha256,
        insured_category:group.querySelector("input").value, special_service:Number(group.querySelector("select").value)};
    });
    return {...scope(), declaration, tax_office_code:value("office"), document_number:Number(value("number")),
      comparison_sha256:info.comparison_sha256, supplements};
  }
  act("login", async () => {
    const password = el("password").value;
    el("password").value = "";
    const result = await api("/api/v1/auth/login", {email:value("email"), password});
    valid(result.access_token, "Не вдалося підтвердити вхід.");
    token = result.access_token;
    show("login", false);
    show("workspace", true);
    notice("Оберіть додаток і місяць, перевірте комплект або звірте заголовок.");
    if (location.hash === "#monthReview") el("monthReview").scrollIntoView();
  });
  act("filters", () => find());
  act("create", async () => {
    if (!confirm("Створити одну нову редакцію за " + listing.month + "?")) { notice("Дію скасовано."); return; }
    const source = Number(value("source"));
    const row = await api(root + "/payroll-periods/" + listing.period_id + "/regulatory-reports/" + listing.kind, {});
    await find(source, row.id);
    notice("Створено чернетку № " + row.id + ".");
  });
  act("capture", () => check(true));
  act("requirements", () => check(false));
  act("header", async () => {
    invalidate();
    valid(!archived(), "Для збереженого архіву використайте звірку.");
    const body = request();
    const result = await api(base() + "/native/preview", body);
    valid(digest(result.archive_sha256) && result.comparison_sha256 === info.comparison_sha256 &&
      result.official_generation === "BLOCKED", "Не вдалося перевірити результат.");
    key = crypto.randomUUID();
    command = body;
    preview = result;
    text("sha", result.archive_sha256);
    text("summary", "Перевірено рядків — " + result.rows_compared + ". Збігів із джерелами — " +
      result.matched_candidate_cells + ". Клітинок без окремого підтвердження — " + result.unverified_declared_cells + ".");
    text("dependencies", "Відкриті питання для перевірки — " +
      new Set([...result.source_dependencies, ...result.unresolved_dependencies]).size +
      ". Повноваження підписантів і застосовність правил перевіряються окремо.");
    show("review", true);
    notice("Внутрішній документ підготовлено. Збережіть обидві контрольні суми окремо.");
  });
  act("save", async () => {
    valid(key && preview && JSON.stringify(request()) === JSON.stringify(command), "Повторіть попередній перегляд.");
    if (!confirm("Зберегти незмінний архів для чернетки № " + value("target") + "?")) {
      notice("Запис скасовано.");
      return;
    }
    const result = await api(base() + "/native/save", {...command, request_key:key, expected_archive_sha256:preview.archive_sha256});
    clearMonthReview();
    valid(result.archive_sha256 === preview.archive_sha256, "Контрольна сума архіву відрізняється.");
    listing.drafts.find(row => row.id === Number(value("target"))).archived = true;
    el("capture").disabled = el("save").disabled = true;
    el("preview").hidden = true;
    el("replay").disabled = false;
    show("retained", true);
    text("receipt", "Внутрішній архів № " + result.id + " збережено. Подання не виконувалося.");
    notice("Архів збережено.");
  });
  act("replay", async () => {
    valid(digest(value("trusted")), "Введіть початковий SHA-256 із незалежного сховища.");
    const result = await api(base() + "/native/reconcile", {...request(), trusted_sha256:value("trusted")});
    valid(result.matched === true, "Звірку не підтверджено.");
    notice("Пакет збігається з контрольним відбитком і повторно прочитаними джерелами ERP.");
  });
  function invalidateHeaderCheck() {
    headerRevision++;
    show("headerResult", false);
    text("headerMatch", "");
    text("headerProof", "");
  }
  function clearHeaderFiles() {
    el("headerFiles").reset();
    invalidateHeaderCheck();
  }
  async function fingerprint(bytes) {
    return Array.from(new Uint8Array(await crypto.subtle.digest("SHA-256", bytes)),
      byte => byte.toString(16).padStart(2, "0")).join("");
  }
  async function fileEvidence(bytes, reference) {
    // Chunks are multiples of three bytes, so padding occurs only in the last one.
    const data = new Uint8Array(bytes), parts = [];
    for (let i = 0; i < data.length; i += 12288) {
      parts.push(btoa(String.fromCharCode(...data.subarray(i, i + 12288))));
    }
    return {reference, sha256:await fingerprint(bytes), content_base64:parts.join("")};
  }
  const formNames = new Map([["d1","Д1"], ["4df","4ДФ"], ["d5","Д5"], ["d6","Д6"]]);
  function clearMonthReview(choices = true) {
    reviewRevision++;
    show("setResult", false);
    el("setForms").replaceChildren();
    text("setProof", "");
    text("grossStatus", "");
    if (choices) {
      el("revisionChoices").replaceChildren();
      el("reviewCorrection").value = "";
      show("reviewCorrectionLabel", false);
    }
  }
  function optionList(kind, key, title, values, selected) {
    if (values.length < 2) return;
    const label = document.createElement("label"), pick = document.createElement("select");
    label.textContent = formNames.get(kind) + " · " + title;
    pick.dataset.key = kind + "_" + key + "_id";
    pick.add(new Option("Оберіть редакцію", ""));
    for (const id of values) pick.add(new Option("Звіт № " + id, id));
    if (selected) pick.value = String(selected);
    label.append(pick);
    el("revisionChoices").append(label);
  }
  function sortedValues(item) {
    if (Array.isArray(item)) return item.map(sortedValues);
    if (item && typeof item === "object") {
      return Object.fromEntries(Object.keys(item).sort().map(key => [key, sortedValues(item[key])]));
    }
    return item;
  }
  function reviewRequest() {
    const data = {month:value("reviewMonth")};
    for (const field of el("revisionChoices").querySelectorAll("select")) {
      if (field.value) data[field.dataset.key] = Number(field.value);
    }
    if (value("reviewCorrection")) data.d1_correction_id = Number(value("reviewCorrection"));
    return data;
  }
  const reviewLabels = new Map([
    ["NO_ARCHIVE", "Немає збереженого архіву."],
    ["CHOOSE_ARCHIVE", "Виберіть збережений звіт і повторіть перевірку."],
    ["NO_SOURCE", "Архів є. Для звірки бракує знімка джерел."],
    ["CHOOSE_SOURCE", "Виберіть звіт зі знімком джерел."],
    ["COMPANY_CHANGED", "Реквізити компанії відрізняються від архівних."],
    ["CORRECTION_ARCHIVE", "Це коригування. Перевірте його окремо за історією змін."],
    ["SOURCE_CHECK_FAILED", "Звірку не пройдено. Перевірте знімок, коригування і повноту джерел."],
    ["SOURCE_CHANGED", "Поточні джерела відрізняються від збережених."],
    ["CURRENT_PAYROLL_MATCH", "Джерела зарплати, податків і виплат збігаються зі збереженими."],
    ["CURRENT_CELLS_MATCH", "Зіставлені дані XML збігаються з поточними записами ERP."]
  ]);
  const grossLabels = new Map([
    ["NOT_COMPARED", "Для зіставлення потрібні первинний Д1 та перевірені джерела 4ДФ."],
    ["ALLOCATION_REVIEW", "Перевірте розподіл сум за місяцями й типами нарахувань."],
    ["GROSS_MATCH", "Склад осіб і суми нарахованого доходу збігаються."],
    ["GROSS_DIFFERS", "Є розбіжності в сумах або складі осіб."]
  ]);
  for (const event of ["input", "change"]) {
    el("monthForm").addEventListener(event, e => clearMonthReview(e.target === el("reviewMonth")));
  }
  act("monthForm", async () => {
    clearMonthReview(false);
    const revision = reviewRevision, turn = generation, data = reviewRequest();
    const current = () => generation === turn && reviewRevision === revision && token &&
      JSON.stringify(data) === JSON.stringify(reviewRequest());
    const result = await api(root + "/payroll-annexes/month-review", data);
    if (!current()) return;
    const mismatch = "Не вдалося підтвердити дані комплекту. Повторіть перевірку.";
    valid(result?.schema === "erp-internal-annex-month-v1" && result.company_id === Number(match[1]) &&
      result.month === data.month && result.review_only === true && result.official_generation === "BLOCKED" &&
      result.statutory_mapping_approved === false && result.regulator_accepted === false &&
      result.signatory_authority_verified === false && result.applicability_assessed === false &&
      result.historical_personnel_projection_verified === false && digest(result.comparison_sha256) &&
      grossLabels.has(result.accrued_gross?.status), mismatch);
    const {comparison_sha256, ...controls} = result;
    const check = await fingerprint(new TextEncoder().encode(JSON.stringify(sortedValues(controls))));
    if (!current()) return;
    valid(check === comparison_sha256, mismatch);
    for (const kind of formNames.keys()) {
      const item = result.reports[kind];
      valid(reviewLabels.has(item?.status) && (!data[kind + "_report_id"] ||
        item.report_id === data[kind + "_report_id"]) && (!data[kind + "_source_id"] ||
        item.source_id === data[kind + "_source_id"]), mismatch);
    }
    el("revisionChoices").replaceChildren();
    const d1 = result.reports.d1;
    show("reviewCorrectionLabel", !!(d1.source_id && d1.report_id));
    for (const [kind, title] of formNames) {
      const item = result.reports[kind];
      if (kind !== "4df") {
        optionList(kind, "report", "архів", item.archive_choices, item.report_id);
        optionList(kind, "source", "знімок джерел", item.source_choices, item.source_id);
      }
      const block = document.createElement("div"), heading = document.createElement("h3");
      heading.textContent = title + (item.report_id ? " · звіт № " + item.report_id : "");
      const description = document.createElement("p");
      description.className = "help";
      description.textContent = reviewLabels.get(item.status);
      if (item.status === "CURRENT_PAYROLL_MATCH") {
        description.textContent += " Працівників — " + item.employee_count + ". Розрахунків — " + item.calculation_count + ".";
      }
      if (item.status === "CURRENT_CELLS_MATCH") {
        description.textContent += " Знімок зі звіту № " + item.source_id + ". Звірено клітинок — " +
          item.matched_candidate_cells + ". Без окремого підтвердження — " + item.unverified_declared_cells + ".";
      }
      block.append(heading, description);
      el("setForms").append(block);
    }
    const gross = result.accrued_gross;
    let message = grossLabels.get(gross.status);
    if (gross.persons_compared !== undefined) message += " Зіставлено осіб — " + gross.persons_compared +
      ". Без пари — " + gross.unmatched_identities + ". З різними сумами — " + gross.different_amounts + ".";
    text("grossStatus", message);
    text("setProof", comparison_sha256);
    show("setResult", true);
    notice("");
  });
  function readRegister(bytes, report) {
    let record;
    try {
      record = JSON.parse(new TextDecoder("utf-8", {fatal:true}).decode(bytes));
    } catch {
      throw new PanelError("Перевірте, чи витяг є файлом JSON у кодуванні UTF-8.");
    }
    valid(record?.version === "erp.annex.header.v1" && record.company_id === Number(match[1]) &&
      record.report_id === report && formNames.has(record.kind) &&
      Array.isArray(record.header_documents) && record.header_documents.length > 0 &&
      record.director && (record.accountant === null || record.accountant?.document_sha256),
      "Перевірте структуру витягу, компанію й номер звіту.");
    return record;
  }
  el("headerFiles").addEventListener("submit", event => event.preventDefault());
  for (const event of ["input", "change"]) el("headerFiles").addEventListener(event, invalidateHeaderCheck);
  el("clearHeaders").addEventListener("click", () => { clearHeaderFiles(); notice(""); });
  act("checkHeaders", async () => {
    invalidateHeaderCheck();
    valid(token && el("headerFiles").reportValidity(), "Заповніть поля звірки й оберіть файли.");
    const turn = generation, revision = headerRevision;
    const report = Number(value("checkReport")), trusted = value("checkTrusted").toLowerCase();
    const extractFile = el("checkExtract").files[0], files = Array.from(el("checkDocuments").files);
    const current = () => turn === generation && revision === headerRevision && token &&
      value("checkReport") === String(report) && value("checkTrusted").toLowerCase() === trusted &&
      el("checkExtract").files[0] === extractFile && el("checkDocuments").files.length === files.length &&
      files.every((file, i) => file === el("checkDocuments").files[i]);
    valid(Number.isInteger(report) && report > 0 && report <= 2147483647 && digest(trusted),
      "Перевірте номер звіту та SHA-256 з журналу.");
    valid(extractFile && files.length > 0 && files.length <= 16, "Оберіть витяг і від 1 до 16 документів.");
    const all = [extractFile, ...files], limit = 32 * 1024 * 1024;
    valid(all.every(file => file.size > 0 && file.size <= 4000000),
      "Перевірте розмір файлів. Кожен має містити дані й бути не більшим за 4 МБ.");
    const tooLarge = "Сумарний розмір пакета після кодування перевищує 32 МіБ.";
    valid(all.reduce((sum, file) => sum + 4 * Math.ceil(file.size / 3), 0) <= limit, tooLarge);
    const raw = await extractFile.arrayBuffer();
    const register = readRegister(raw, report);
    const expected = new Set([...register.header_documents, register.director.document_sha256]);
    if (register.accountant) expected.add(register.accountant.document_sha256);
    const missing = "Виберіть усі документи з витягу по одному разу, без інших файлів.";
    valid(expected.size === files.length, missing);
    const extract = await fileEvidence(raw, "register"), documents = [];
    for (const file of files) {
      if (!current()) return;
      const item = await fileEvidence(await file.arrayBuffer(), "document-" + (documents.length + 1));
      valid(item.sha256 !== extract.sha256 && expected.delete(item.sha256), missing);
      documents.push(item);
    }
    const data = {trusted_sha256:trusted, extract, documents};
    // All transmitted values are ASCII. Account for the full JSON envelope.
    valid(JSON.stringify(data).length <= limit, tooLarge);
    if (!current()) return;
    const result = await api(root + "/payroll-regulatory-reports/" + report + "/annex-archive/header-check", data);
    if (!current()) return;
    const mismatch = "Звірку не підтверджено. Перевірте номер звіту, витяг і документи.";
    valid(result?.status === "HEADER_SOURCE_MATCH" && result.company_id === Number(match[1]) &&
      result.report_id === report && result.kind === register.kind &&
      result.reporting_month === register.reporting_month && result.document_type === register.document_type &&
      result.filing_date === register.filing_date && result.trusted_sha256 === trusted &&
      result.extract_sha256 === extract.sha256 && digest(result.xml_sha256) && digest(result.comparison_sha256) &&
      JSON.stringify(result.documents_sha256) === JSON.stringify(documents.map(doc => doc.sha256).sort()) &&
      result.official_generation === "BLOCKED" && result.statutory_mapping_approved === false &&
      result.regulator_accepted === false && result.signatory_authority_verified === false &&
      result.issuer_authenticated === false, mismatch);
    const canonical = Object.fromEntries(Object.keys(result).sort().filter(k => k !== "comparison_sha256")
      .map(k => [k, result[k]]));
    const actual = await fingerprint(new TextEncoder().encode(JSON.stringify(canonical)));
    if (!current()) return;
    valid(actual === result.comparison_sha256, mismatch);
    text("headerMatch", formNames.get(result.kind) + " · звіт № " + report + " за " + result.reporting_month +
      ". Дата заповнення " + result.filing_date + ". Заголовок і реквізити підписантів збігаються з витягом.");
    text("headerProof", actual);
    show("headerResult", true);
    notice("");
  });
  for (const id of ["packet", "xml"]) act(id, async () => {
    const reply = await api(base() + (id === "xml" ? "/internal.xml" : "/packet"), null, true);
    const bytes = await reply.arrayBuffer();
    const expected = reply.headers.get(id === "xml" ? "X-ERP-XML-SHA256" : "X-ERP-Archive-SHA256");
    const actual = Array.from(new Uint8Array(await crypto.subtle.digest("SHA-256", bytes)),
      byte => byte.toString(16).padStart(2, "0")).join("");
    valid(actual === expected, "Завантаження зупинено. Контрольна сума не збігається.");
    const link = document.createElement("a");
    link.href = URL.createObjectURL(new Blob([bytes], {type:"application/octet-stream"}));
    link.download = "INTERNAL_" + listing.kind + "_" + listing.month + "_" + value("target") + (id === "xml" ? ".xml" : ".json");
    link.click();
    setTimeout(() => URL.revokeObjectURL(link.href), 15000);
    notice("Контрольна сума збігається. Зберігайте документ у захищеному місці.");
  });
  el("logout").addEventListener("click", logout);
  window.addEventListener("pagehide", logout);
  for (const id of ["kind", "month"]) el(id).addEventListener("input", () => {
    resetList();
    notice("");
  });
  for (const id of ["source", "target", "correction"]) el(id).addEventListener("input", choose);
  el("header").addEventListener("input", invalidate);
  text("company", "Компанія № " + match[1]);
  if (window.isSecureContext && crypto.subtle && crypto.randomUUID) {
    el("signin").disabled = false;
  } else {
    notice("Відкрийте ERP через захищене з’єднання в сучасному браузері.");
  }
})();

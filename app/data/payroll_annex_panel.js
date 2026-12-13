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
    notice("Виберіть форму і закритий місяць.");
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

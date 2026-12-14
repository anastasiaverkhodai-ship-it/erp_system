(() => {
  "use strict";
  const $ = id => document.getElementById(id);
  const show = (id, on) => { $(id).hidden = !on; };
  const display = (id, text) => { $(id).textContent = text; };
  const value = id => $(id).value.trim();
  const day = iso => iso ? iso.split("-").reverse().join(".") : "—";
  const prefix = () => "/companies/" + companyId + "/control";
  let token = "", companyId, controller, status, openItem, selected, historyPage, section = "queue";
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
      if (controller === turn) {
        note(result);
        if (result) $("notice").scrollIntoView({block:"nearest"});
      }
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
  async function api(path, body) {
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

  const kinds = {
    payment:"Платіж", trade:"Торговий документ", warehouse:"Складський документ",
    period:"Обліковий період", policy:"Правило підприємства"
  };
  const labels = {
    draft:"Чернетка", pending:"На погодженні", exception:"Потрібен виняток",
    approved:"Погоджено", rejected:"Відхилено", withdrawn:"Відкликано",
    stale:"Дані змінено", blocked:"Заблоковано"
  };
  const commands = {
    propose:"Запропонувати ліміт", submit:"Подати на погодження", approve:"Погодити",
    allow:"Дозволити виняток", reject:"Відхилити", withdraw:"Відкликати"
  };
  const results = {
    propose:"Запропоновано ліміт", submit:"Подано на погодження", approve:"Погоджено",
    allow:"Виняток дозволено", reject:"Відхилено", withdraw:"Відкликано"
  };
  const operations = {INSERT:"Створення", UPDATE:"Зміна", DELETE:"Видалення", TRUNCATE:"Очищення",
    VIEW:"Перегляд", EXPORT:"Вивантаження", DENIED:"Відмова"};
  const tables = {
    control_events:"Внутрішній контроль", treasury_events:"Казначейство", trade_documents:"Торгові документи",
    trade_document_lines:"Рядки торгових документів", payments:"Платежі", documents:"Складські документи",
    document_lines:"Рядки складських документів", accounting_periods:"Облікові періоди",
    accounts:"Рахунки обліку", bank_accounts:"Банківські рахунки", journal_entries:"Журнал проводок",
    journal_entry_lines:"Рядки проводок", users:"Користувачі", companies:"Підприємства",
    user_company_roles:"Ролі працівників", counterparties:"Контрагенти", employees:"Працівники"
  };
  const tones = {pending:"warn", exception:"warn", blocked:"red", stale:"red", rejected:"red",
    withdrawn:"gray", draft:"gray"};
  const nav = [...document.querySelectorAll("nav button")];
  const pages = {queue:0,decisions:0};
  const pageSize = 20;
  const cursors = [null];
  const keys = new Map();
  const digits = n => Number.isSafeInteger(n) && n > 0;
  const dates = new Intl.DateTimeFormat("uk-UA",{dateStyle:"short", timeStyle:"medium", timeZone:"Europe/Kyiv"});
  const timestamp = iso => dates.format(new Date(iso));
  const normalize = s => String(s ?? "").toLocaleLowerCase("uk-UA");
  const matches = (id, parts) => parts.some(part => normalize(part).includes(normalize(value(id))));
  const staff = id => id == null ? "Без користувача" : "Користувач №" + id;
  const target = row => kinds[row.kind] + " №" + row.target_id;
  function money(raw, currency = "UAH") {
    if (raw == null) return "—";
    const [whole, fraction] = String(raw).split(".");
    const amount = whole.replace(/\B(?=(\d{3})+(?!\d))/g,"\u00a0") + "," + (fraction || "").padEnd(2,"0");
    return amount + "\u00a0" + (currency === "UAH" ? "грн" : currency);
  }
  function pair(main, extra) {
    const box = element("div");
    box.append(element("strong",main));
    if (extra) box.append(element("small",extra));
    return box;
  }
  function table(id, title, columns, rows, empty) {
    const host = $(id);
    host.scrollTop = 0;
    if (!rows.length) {
      host.replaceChildren(element("p", empty, "empty"));
      return;
    }
    const grid = element("table");
    grid.setAttribute("aria-label", title);
    const head = grid.createTHead().insertRow();
    for (const label of columns) {
      const col = element("th",label);
      col.scope = "col";
      head.append(col);
    }
    const body = grid.createTBody();
    for (const cells of rows) {
      const tr = body.insertRow();
      cells.forEach((v,i) => {
        const cell = tr.insertCell();
        cell.dataset.label = columns[i];
        if (v instanceof Node) cell.append(v);
        else cell.textContent = v ?? "—";
      });
    }
    host.replaceChildren(grid);
  }
  function slice(rows, area, targetId, render) {
    const host = $(targetId);
    pages[area] = Math.min(pages[area],Math.max(0,Math.ceil(rows.length/pageSize)-1));
    const first = pages[area] * pageSize;
    const end = Math.min(first + pageSize,rows.length);
    host.replaceChildren();
    if (rows.length) host.append(element("span",(first+1) + "–" + end + " з " + rows.length));
    if (rows.length > pageSize) {
      const move = dir => {
        pages[area] += dir;
        render();
        $(area).scrollIntoView({block:"start"});
      };
      const previous = button("Назад",()=>move(-1)), next = button("Далі",()=>move(1));
      previous.disabled = !first;
      next.disabled = end === rows.length;
      host.append(previous,next);
    }
    return rows.slice(first,end);
  }
  function metric(label, number, warn = false) {
    const n = element("div",label,warn ? "metric warn" : "metric");
    n.append(element("strong",number,String(number).length > 15 ? "compact" : ""));
    return n;
  }
  function updateHeader() {
    const {company_name,items,limit} = status;
    const count = state => items.filter(row=>row.state === state).length;
    const rule = items.find(row=>row.kind === "policy");
    display("caption", company_name);
    $("metrics").replaceChildren(
      metric("На розгляді", count("pending") + count("exception")),
      metric("З них винятків", count("exception"), count("exception") > 0),
      metric("Погоджено", count("approved")),
      metric("Разовий ліміт", limit == null ? "Не задано" : money(limit))
    );
    display("alert",limit == null ?
      "Щоб увімкнути маршрут, потрібен ліміт підприємства й погодження іншої уповноваженої особи." :
      rule?.state === "pending" ? "Новий ліміт на погодженні. Поки діє попередній ліміт." : "");
    $("policy").onclick = rule ? () => review(rule) : null;
    show("policy",rule);
    show("auditTab",status.can_audit);
  }
  function queue() {
    if (!status) return;
    const kind = value("kind"), state = value("state");
    const rows = status.items.filter(row =>
      (!kind || row.kind === kind) &&
      (!state || (state === "mine" ? row.actions.length : row.state === state)) &&
      matches("search",[row.title,row.subtitle, target(row),row.target_id,labels[row.state],
        ...Object.values(row.details || {})]));
    const priority = row => {
      if (row.actions.some(a=>a === "approve" || a === "allow")) return 0;
      if (row.state === "pending" || row.state === "exception") return 1;
      if (row.actions.includes("submit")) return 2;
      if (row.state === "blocked" || row.state === "stale") return 3;
      return 4;
    };
    rows.sort((a,b)=>priority(a)-priority(b));
    const cells = slice(rows,"queue","page",queue).map(row => {
      const label = element("span", labels[row.state], "tag " + (tones[row.state] || ""));
      const action = button(row.actions.length ? "Розглянути" : "Деталі",()=>review(row),
        row.actions.length ? "primary" : "");
      action.setAttribute("aria-label", action.textContent + " · " + row.title);
      action.dataset.item = row.kind;
      action.dataset.id = row.target_id;
      const amount = row.amount == null ? "—" : money(row.amount,row.currency);
      return [pair(row.title,row.subtitle), pair(kinds[row.kind],day(row.day)),
        pair(amount,row.exception ? "Окрема перевірка" : null),label,action];
    });
    table("requests","Погодження",["Документ або дія","Вид та дата","Сума","Стан","Перегляд"],cells,
      status.items.length ? "Збігів немає. Перевірте пошук і фільтри." : "Немає доступних операцій.");
  }
  function decisions() {
    if (!status) return;
    const rows = status.decisions.filter(row=>matches("searchDecision",[
      results[row.action],target(row),staff(row.actor_id),row.reason,timestamp(row.created_at),row.id,
      row.amount,money(row.amount,row.currency)
    ]));
    const cells = slice(rows,"decisions","decisionPage",decisions).map(row=>[
      pair(timestamp(row.created_at),"Рішення №" + row.id),
      pair(target(row), row.amount == null ? "" : money(row.amount,row.currency)),
      staff(row.actor_id),results[row.action],row.reason
    ]);
    table("events","Рішення",["Час","Об’єкт","Хто","Рішення","Підстава"],cells,
      status.decisions.length ? "За запитом немає рішень." : "Немає доступних рішень.");
  }
  function history() {
    if (!historyPage) return;
    const op = value("operation");
    const rows = historyPage.rows.filter(row=>(!op || row.operation === op) &&
      matches("searchHistory",[row.id, timestamp(row.created_at), tables[row.entity], row.entity, row.entity_id,
        staff(row.actor_id), ...row.changed]));
    const cells = rows.map(row=>[
      pair(timestamp(row.created_at),"Подія №" + row.id),
      staff(row.actor_id), pair(tables[row.entity] || row.entity,
        (tables[row.entity] ? row.entity + " · " : "") + (row.entity_id == null ? "—" : "№" + row.entity_id)),
      operations[row.operation] || row.operation,row.changed.join(", ") || "—"
    ]);
    table("changes","Журнал змін",["Час","Хто","Запис","Дія","Поля або результат"],cells,
      historyPage.rows.length ? "Збігів на цій сторінці немає." : "У журналі немає доступних записів.");
    $("recent").disabled = cursors.length < 2;
    $("earlier").disabled = historyPage.next == null;
    display("changeCount","Сторінка " + cursors.length + " · Записів " + rows.length + " із " + historyPage.rows.length);
  }
  async function loadHistory(page) {
    check(status?.can_audit);
    const before = page.at(-1);
    check(before == null || digits(before));
    const result = await api(prefix() + "/history" + (before ? "?before=" + before : ""));
    check(Array.isArray(result.rows) && (result.next == null || digits(result.next)));
    cursors.splice(0,cursors.length,...page);
    historyPage = result;
    history();
  }
  function choose(name) {
    section = name;
    for (const item of nav) {
      const selected = item.dataset.section === name;
      item.setAttribute("aria-pressed",selected);
      show(item.dataset.section,selected);
    }
  }
  for (const item of nav) item.onclick = () => {
    const name = item.dataset.section;
    if (name === "history") {
      run(async () => {await loadHistory([null]); choose(name);});
    } else {
      note();
      choose(name);
    }
  };
  $("recent").onclick = () => run(()=>loadHistory(cursors.slice(0,-1)));
  $("earlier").onclick = () => run(()=>loadHistory([...cursors,historyPage.next]));
  $("searchHistory").oninput = $("operation").onchange = history;
  $("searchDecision").oninput = () => { pages.decisions = 0; decisions(); };
  $("kind").onchange = $("state").onchange = $("search").oninput = () => { pages.queue = 0; queue(); };
  options("kind",[["","Усі операції"], ...Object.entries(kinds)]);
  options("state",[["","Усі стани"], ["mine","Доступні мені дії"], ...Object.entries(labels)]);

  function cancelChoice() {
    selected = null;
    $("decisionForm").reset();
    $("rule").required = false;
    $("rule").replaceChildren();
    show("ruleInput",false);
    for (const id of ["reason","limit","rule"]) $(id).setCustomValidity("");
    show("decisionForm",false);
    show("choices",true);
    display("choice","");
  }
  function closeDecision() {
    openItem = null;
    cancelChoice();
    if ($("decision").open) $("decision").close();
    $("trail").open = false;
    for (const id of ["choices","decisionTitle","decisionInfo","facts","warning","steps"]) display(id,"");
  }
  $("close").onclick = closeDecision;
  $("decision").oncancel = event => {event.preventDefault(); closeDecision();};
  $("cancel").onclick = cancelChoice;
  function ruleChoices(row, action) {
    return row.kind === "warehouse" && action === "submit" && Array.isArray(row.rules) ? row.rules : [];
  }
  function select(action) {
    selected = action;
    show("choices",false);
    show("decisionForm",true);
    show("limitInput",action === "propose");
    $("limit").required = action === "propose";
    const rules = ruleChoices(openItem,action);
    show("ruleInput",rules.length);
    $("rule").required = rules.length > 0;
    const choices = rules.map(r=>[r.id,"№" + r.id + " · " + r.name]);
    if (rules.length > 1) choices.unshift(["","Оберіть правило проведення"]);
    options("rule",choices);
    display("choice",commands[action]);
    $("commit").className = ["withdraw","reject"].includes(action) ? "danger" : "primary";
    display("commit",commands[action]);
    $(rules.length > 1 ? "rule" : action === "propose" ? "limit" : "reason").focus();
  }
  function review(row) {
    closeDecision();
    openItem = row;
    display("decisionTitle",row.title);
    display("decisionInfo",row.subtitle || "");
    const facts = $("facts");
    function field(k,v) {
      if (v != null && v !== "") facts.append(element("dt",k),element("dd",v));
    }
    field("Об’єкт",target(row));
    field("Стан",labels[row.state]);
    if (row.day) field("Дата",day(row.day));
    if (row.amount != null) field(row.kind === "policy" ? "Ліміт у рішенні" : "Сума",money(row.amount,row.currency));
    if (row.kind === "policy" || row.exception) field("Чинний ліміт",status.limit == null ? "Не задано" : money(status.limit));
    for (const [k,v] of Object.entries(row.details || {})) field(k,v);
    const previous = status.decisions.filter(event => event.kind === row.kind && event.target_id === row.target_id);
    show("trail",previous.length);
    for (const item of previous) {
      const entry = element("p");
      entry.append(element("strong",results[item.action] + (item.amount == null ? "" : " · " + money(item.amount,item.currency))),
        element("small",timestamp(item.created_at)+" · "+staff(item.actor_id)),element("span",item.reason));
      $("steps").append(entry);
    }
    const warnings = [];
    if (row.kind === "policy") warnings.push(status.limit == null ?
      "Після погодження ліміту для підприємства ввімкнеться обов’язковий маршрут контролю." :
      "Після зміни ліміту перевірте незавершені операції. Для них може знадобитися повторне погодження.");
    if (row.exception && ["pending","draft","exception"].includes(row.state))
      warnings.push("Після погодження потрібен окремий дозвіл на цей виняток.");
    if (row.kind !== "policy" && row.state === "approved")
      warnings.push("Рішення збережено. Для виконання операції відкрийте відповідний розділ ERP.");
    if (!row.actions.length) warnings.push("Наразі доступний лише перегляд.");
    display("warning",warnings.join(" "));
    for (const action of row.actions) {
      if (!Object.hasOwn(commands,action)) continue;
      const b = button(commands[action],()=>select(action),
        ["reject","withdraw"].includes(action) ? "danger" : "primary");
      b.dataset.action = action;
      $("choices").append(b);
    }
    $("decision").showModal();
    $("decision").scrollTop = 0;
  }
  async function refresh() {
    const data = await api(prefix() + "/status");
    check(data.company_id === companyId && companyId === Number(value("company")) &&
      Array.isArray(data.items) && Array.isArray(data.decisions) &&
      data.items.every(r => Object.hasOwn(kinds,r.kind) && Object.hasOwn(labels,r.state) && digits(r.target_id) &&
        Array.isArray(r.actions) && (!r.actions.length || /^[a-f0-9]{64}$/.test(r.hash))));
    status = data;
    historyPage = null;
    cursors.splice(0,cursors.length,null);
    display("changes","");
    display("changeCount","");
    updateHeader();
    queue();
    decisions();
    if (section === "history") {
      choose("queue");
      if (data.can_audit) {
        await loadHistory([null]);
        choose("history");
      }
    }
    show("companyArea",true);
  }
  function clearCompany() {
    closeDecision();
    status = historyPage = companyId = null;
    keys.clear();
    pages.queue = pages.decisions = 0;
    cursors.splice(0,cursors.length,null);
    choose("queue");
    show("companyArea",false);
    show("auditTab",false);
    show("policy",false);
    $("policy").onclick = null;
    for (const id of ["kind","state","operation","search","searchHistory","searchDecision"]) $(id).value = "";
    for (const id of ["caption","metrics","alert","requests","page","events","decisionPage","changes","changeCount"])
      display(id,"");
    $("refresh").disabled = !value("company");
  }
  async function switchCompany() {
    clearCompany();
    if (!value("company")) return;
    companyId = Number(value("company"));
    check(digits(companyId));
    await refresh();
  }
  $("refresh").onclick = () => run(async () => {
    if (!status) return switchCompany();
    try {await refresh();}
    catch (error) {clearCompany(); throw error;}
    return "Дані оновлено.";
  });
  async function write(data) {
    // Keep retries in memory only. A timeout does not imply the server rolled back.
    const path = prefix() + "/actions";
    const signature = JSON.stringify([path,data]);
    if (!keys.has(signature)) keys.set(signature,Array.from(crypto.getRandomValues(new Uint8Array(16)),
      n => n.toString(16).padStart(2,"0")).join(""));
    try {
      await api(path,{...data,request_key:keys.get(signature)});
      keys.delete(signature);
    } catch (error) {
      if (status && controller) {
        try {await refresh();}
        catch {clearCompany();}
      }
      throw error;
    }
    try {
      await refresh();
    } catch {
      clearCompany();
      throw new Problem("Рішення збережено. Оновіть дані, щоб перевірити поточний стан.");
    }
    return results[data.action] + ". Рішення доступне в історії.";
  }
  for (const id of ["reason","limit","rule"]) $(id).oninput = () => $(id).setCustomValidity("");
  function invalid(id, text) {
    $(id).setCustomValidity(text);
    $(id).reportValidity();
  }
  $("decisionForm").onsubmit = event => {
    event.preventDefault();
    if (controller || !openItem?.actions.includes(selected)) return;
    const reason = value("reason").normalize("NFC").replace(/[ ]+/g," ");
    if (Array.from(reason).length < 3 || /\p{C}/u.test(reason))
      return invalid("reason","Введіть підставу від 3 символів в одному рядку.");
    const {kind,target_id,hash} = openItem;
    const data = {kind,target_id,hash,action:selected,reason};
    const rules = ruleChoices(openItem,selected);
    if (rules.length) {
      const rule = Number(value("rule"));
      if (!digits(rule) || !rules.some(r=>r.id === rule))
        return invalid("rule","Оберіть правило проведення для цього документа.");
      data.rule_id = rule;
    }
    if (selected === "propose") {
      const raw = value("limit").replace(",",".");
      if (!/^\d{1,14}(?:\.\d{1,2})?$/.test(raw) || !/[1-9]/.test(raw))
        return invalid("limit","Вкажіть додатну суму в гривнях до 14 цифр перед комою та до 2 після неї.");
      const [whole,fraction = ""] = raw.split(".");
      data.limit = whole.replace(/^0+(?=\d)/,"") + "." + fraction.padEnd(2,"0");
    }
    closeDecision();
    run(()=>write(data));
  };
  choose("queue");
})();

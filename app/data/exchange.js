(() => {
  "use strict";
  const $ = id => document.getElementById(id);
  const show = (id, on) => { $(id).hidden = !on; };
  const display = (id, text) => { $(id).textContent = text; };
  const value = id => $(id).value.trim();
  const prefix = () => "/companies/" + companyId + "/exchange";
  let token = "", companyId, controller, status, opened, retryId, downloadUrl;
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
      if (controller === turn) $("details").close();
      if (controller === turn) note(error instanceof Problem ? error.message :
        "Відповідь не отримано. Оновіть журнал перед повторною спробою.", true);
    } finally {
      if (controller === turn) {
        controller = null;
        $("workspace").inert = $("login").inert = false;
      }
    }
  }
  async function api(path, body, binary = false) {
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
    if (response.ok && binary) {
      const file = await response.blob();
      if (signal.aborted) throw new Problem();
      return file;
    }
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
      check(window.isSecureContext && crypto.subtle, "Для захищеного обміну відкрийте ERP через HTTPS.");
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
    bank_statement:"Банківська виписка", payment:"Платіж", counterparty:"Контрагент",
    trade:"Торговий документ", tax:"Податкова звітність", edi:"Електронний документ", receipt:"Внутрішня квитанція"
  };
  const hints = {
    bank_statement:"Виписка в JSON за форматом ERP або Приват24 для бізнесу. Перевірте рахунок і валюту.",
    payment:"JSON вихідного платежу в гривнях. ERP створить чернетку для перевірки.",
    trade:"Торговий документ із рядками у форматі JSON. Перевірте коди контрагента й номенклатури.",
    counterparty:"Картка у форматі JSON. Потрібні назва та код контрагента.",
    tax:"ZIP з модуля податку на прибуток. Перевірка файлу не надсилає звіт до ДПС.",
    edi:"Електронний документ за форматом ERP у JSON. Перед обміном звірте реквізити з партнером.",
    receipt:"Квитанція у форматі JSON має стосуватися вказаного файлу ERP."
  };
  const targets = {
    counterparty:"Номер контрагента", payment:"Номер платежу", trade:"Номер торгового документа",
    edi:"Номер торгового документа", bank_statement:"Номер виписки"
  };
  const states = {
    pending:"У черзі", processing:"В обробці", sent:"Відправлено", failed:"Помилка",
    unknown:"Потрібна звірка", exhausted:"Спроби вичерпано"
  };
  const channels = {webhook:"Вебхук", api:"API", email:"Електронна пошта"};
  const outcomes = {received:"Одержано",rejected:"Відхилено"};
  const flows = {import:"Імпорт", export:"Експорт"};
  const dates = new Intl.DateTimeFormat("uk-UA",{dateStyle:"short", timeStyle:"medium", timeZone:"Europe/Kyiv"});
  const timestamp = iso => iso ? dates.format(new Date(iso)) : "—";
  const valid = n => Number.isSafeInteger(n) && n > 0 && n <= 2147483647;
  const toOptions = values => values.map(key => [key,kinds[key]]);
  const nav = [...document.querySelectorAll("nav button")];
  const pages = {filePages:0,deliveryPages:0};
  const keys = new Map();
  const hex = bytes => Array.from(bytes, n=>n.toString(16).padStart(2,"0")).join("");
  const normalize = s => String(s ?? "").toLocaleLowerCase("uk-UA");
  const matches = (id, parts) => parts.some(part => normalize(part).includes(normalize(value(id))));
  const fileLabel = f => kinds[f.kind] + " · №" + f.id;
  const packet = id => status.files.find(f=>f.id === id);
  const channelTitle = code => {
    const current = status.channels.find(c=>c.code === code);
    return channels[code] + (current ? " · " + current.label : "");
  };
  const shield = "M12 2l8 3v6c0 5-3 8-8 11-5-3-8-6-8-11V5z M8 12l3 3 5-6";
  function metric(label, number, path, warn = false) {
    const box = element("div",null,warn ? "metric warn" : "metric");
    const svg = document.createElementNS("http://www.w3.org/2000/svg","svg");
    for (const [k,v] of Object.entries({viewBox:"0 0 24 24", fill:"none", stroke:"currentColor",
      "stroke-width":1.8,"stroke-linecap":"round","stroke-linejoin":"round","aria-hidden":true}))
      svg.setAttribute(k,v);
    const line = document.createElementNS(svg.namespaceURI,"path");
    line.setAttribute("d",path);
    svg.append(line);
    const text = element("div",label);
    text.append(element("strong",number));
    box.append(svg,text);
    return box;
  }
  function metrics() {
    const {files,deliveries} = status;
    const pending = deliveries.filter(r=>["pending","processing"].includes(r.status)).length;
    const failed = deliveries.filter(r=>["unknown","failed","exhausted"].includes(r.status)).length;
    $("metrics").replaceChildren(
      metric("Файли",files.length,"M6 3h8l5 5v13H5V3h1m8 0v6h5M9 13h6m-6 4h4"),
      metric("Перевірені підписи",files.filter(f=>f.verified).length,shield),
      metric("До відправки",status.can_send ? pending : "—","M3 5h18v14H3z M3 6l9 7 9-7"),
      metric("Потребують уваги",status.can_send ? failed : "—","M12 3l10 17H2L12 3zm0 6v5m0 3v.1",failed > 0)
    );
  }
  function choose(section) {
    for (const tab of nav) {
      const active = tab.dataset.section === section;
      tab.setAttribute("aria-pressed", String(active));
      show(tab.dataset.section, active);
    }
  }
  for (const tab of nav) tab.onclick = () => {note();choose(tab.dataset.section);};
  $("new").onclick = () => {note();choose("prepare");};
  function pair(primary, secondary) {
    const item = element("div");
    item.append(element("strong",primary));
    if (secondary) item.append(element("small",secondary));
    return item;
  }
  function table(id, pager, columns, rows, empty, renderRow) {
    const n = rows.length;
    const page = pages[pager] = Math.max(0, Math.min(pages[pager], Math.ceil(n / 15)-1));
    const offset = page * 15;
    const refresh = next => {
      pages[pager] = next;
      table(id,pager,columns,rows,empty,renderRow);
      $(id).scrollTop = 0;
      $(id).scrollIntoView({block:"nearest"});
    };
    $(pager).replaceChildren();
    if (!n) {
      $(id).replaceChildren(element("p",empty,"empty"));
      return;
    }
    const grid = element("table");
    const head = grid.createTHead().insertRow();
    for (const col of columns) {
      const th = element("th",col);
      th.scope = "col";
      head.append(th);
    }
    const body = grid.createTBody();
    for (const item of rows.slice(offset,offset+15)) {
      const row = body.insertRow();
      renderRow(item).forEach((value,i) => {
        const cell = row.insertCell();
        cell.dataset.label = columns[i];
        if (value instanceof Node) cell.append(value);
        else cell.textContent = value;
      });
    }
    $(id).replaceChildren(grid);
    $(pager).append(element("span",(offset + 1) + "–" + Math.min(n,offset+15) + " з " + n));
    if (n > 15) {
      const back = button("Назад",()=>refresh(page-1));
      const forward = button("Далі",()=>refresh(page+1));
      back.disabled = page === 0;
      forward.disabled = offset+15 >= n;
      $(pager).append(back,forward);
    }
  }
  function fileState(f) {
    if (f.kind === "receipt" && Object.hasOwn(outcomes,f.receipt_state))
      return element("span",outcomes[f.receipt_state],f.receipt_state === "received" ? "tag" : "tag red");
    return element("span",f.verified ? "Перевірено":"Без перевірки",f.verified ? "tag":"tag gray");
  }
  function files() {
    const rows = status.files.filter(f=>(!value("kind") || f.kind === value("kind")) &&
      (!value("flow") || f.flow === value("flow")) &&
      matches("search",[f.filename,f.id,f.sha256,kinds[f.kind],f.target_id]));
    table("files","filePages",["Файл","Напрям","Створено","Підпис або відповідь","Перегляд"],rows,
      status.files.length ? "За цими умовами файлів немає." : "Поки що немає доступних файлів.",f=>[
        pair(fileLabel(f),f.filename),element("span",flows[f.flow],f.flow==="import"?"tag":"tag gray"),
        timestamp(f.created_at),fileState(f),
        button("Відкрити",()=>openFile(f))
      ]);
  }
  function stateTag(state) {
    const tone = ["failed","exhausted"].includes(state) ? "red" :
      state==="unknown" ? "warn" : state==="sent" ? "" : "gray";
    return element("span",states[state],"tag "+tone);
  }
  function deliveries() {
    const rows = status.deliveries.filter(r=>(!value("deliveryState") || r.status === value("deliveryState")) &&
      matches("findDelivery",[r.id,r.file_id,packet(r.file_id)?.filename,channelTitle(r.channel)]));
    table("deliveries","deliveryPages",["Сповіщення","Канал","Стан","Спроб","Наступна спроба","Дія"],rows,
      status.deliveries.length ? "За цими умовами сповіщень немає." : "Сповіщень ще немає.",r=>{
        const info = element("div");
        info.append(stateTag(r.status));
        if (r.error) info.append(element("small",r.error));
        if (r.status === "unknown") info.append(element("small","Звірте отримання з адресатом."));
        const action = r.can_retry ? button("Повторити",()=>openRetry(r)) :
          packet(r.file_id) ? button("До файлу",()=>openFile(packet(r.file_id))) : "—";
        return [pair("№"+r.id+" · файл №"+r.file_id,timestamp(r.created_at)),
          channelTitle(r.channel),info,r.attempts,timestamp(r.next_at),action];
      });
  }
  for (const id of ["search","kind","flow"]) $(id).oninput = () => {pages.filePages = 0;files();};
  for (const id of ["findDelivery","deliveryState"]) $(id).oninput = () => {pages.deliveryPages = 0;deliveries();};
  function openRetry(r) {
    retryId = r.id;
    display("retryText","Сповіщення №" + r.id + " про файл №" + r.file_id + ". Канал — " +
      channelTitle(r.channel) + ". Спочатку переконайтеся, що адресат ще не отримав повідомлення.");
    $("repeat").showModal();
  }
  $("cancelRetry").onclick = () => $("repeat").close();
  $("retry").onclick = () => {
    $("repeat").close();
    run(() => write("/retry",{delivery_id:retryId}));
  };
  function deliveryHistory(file) {
    $("history").open = false;
    $("attempts").replaceChildren();
    const rows = status.can_send && Array.isArray(file.history) ? file.history.filter(r=>
      valid(r.id) && Object.hasOwn(channels,r.channel) && Object.hasOwn(states,r.status) &&
      Number.isInteger(r.attempts) && r.attempts >= 0 && Number.isFinite(Date.parse(r.created_at))
    ).sort((a,b)=>b.id-a.id).slice(0,39) : [];
    show("history",rows.length > 0);
    for (const row of rows) {
      const item = element("li");
      const heading = element("div",null,"row between");
      heading.append(element("strong",channels[row.channel]+" · №"+row.id),stateTag(row.status));
      item.append(heading,element("small",timestamp(row.created_at)+" · Спроб "+row.attempts));
      // Error labels are mapped from a closed list on the server. No transport
      // payload, address, raw response or credential is needed in this view.
      if (row.error) item.append(element("small",row.error));
      $("attempts").append(item);
    }
  }
  function openFile(f) {
    opened = f;
    display("fileTitle",fileLabel(f));
    deliveryHistory(f);
    const signers = f.verified && Array.isArray(f.key_ids) ?
      f.key_ids.filter(id=>typeof id === "string" && /^[A-Za-z0-9._-]{1,60}$/.test(id)) : [];
    $("facts").replaceChildren();
    for (const [k,v] of [
      ["Напрям",flows[f.flow]],["Файл",f.filename],["Створено",timestamp(f.created_at)],
      ["Користувач","№"+f.actor_id],[f.kind==="receipt" ? "Вихідний файл" : "Запис у системі",f.target_id ? "№"+f.target_id : "—"],
      ["Розмір",f.size.toLocaleString("uk-UA")+" Б"],["SHA-256",f.sha256],
      ["Окремий підпис файлу",f.verified ? "Перевірено" : "Без перевірки"],
      ...(signers.length ? [["Ідентифікатори ключів",signers.join(", ")]] : []),
      ...(f.kind === "receipt" && Object.hasOwn(outcomes,f.receipt_state) ?
        [["Внутрішня квитанція",outcomes[f.receipt_state]+" · без статусу ДПС"]] : [])
    ]) $("facts").append(element("dt",k),element("dd",v));
    $("sig").value = "";
    $("key").value = $("channel").value = "";
    $("signing").open = $("notification").open = false;
    show("notification",status.can_send);
    const available = status.channels.filter(c=>
      !status.deliveries.some(r=>r.file_id === f.id && r.channel === c.code));
    options("channel",[["","Оберіть канал"],...available.map(c=>[c.code,channelTitle(c.code)])]);
    show("sendForm",!!available.length);
    show("noChannels",!available.length);
    display("noChannels",status.channels.length ? "Сповіщення за всіма доступними каналами вже є на вкладці «Доставка»." :
      "Для підприємства немає налаштованих каналів.");
    show("verifyForm",!!status.keys.length);
    show("noKeys",!status.keys.length);
    $("details").showModal();
    $("details").scrollTop = 0;
  }
  $("close").onclick = () => $("details").close();
  $("details").onclose = () => { $("sig").value = ""; };
  function revoke() {
    if (downloadUrl) URL.revokeObjectURL(downloadUrl);
    downloadUrl = null;
  }
  async function download(challenge) {
    const file = opened;
    const url = prefix()+"/files/"+file.id+(challenge ? "/challenge" : "/download");
    const turn = controller;
    const blob = await api(url,null,true);
    if (challenge) check(blob.size > 0);
    else {
      const hash = await crypto.subtle.digest("SHA-256",await blob.arrayBuffer());
      check(hex(new Uint8Array(hash)) === file.sha256 && blob.size === file.size,
        "Копія не збігається з записом у журналі. Оновіть дані та повторіть завантаження.");
    }
    if (controller !== turn) return;
    revoke();
    downloadUrl = URL.createObjectURL(blob);
    const link = element("a");
    link.download = challenge ? "erp-"+file.id+"-challenge.bin" :
      file.filename.replace(/[^\p{L}\p{N}_.-]/gu,"_");
    link.href = downloadUrl;
    link.click();
  }
  $("download").onclick = () => run(()=>download(false));
  $("challenge").onclick = () => run(()=>download(true));
  function importFields() {
    const kind = value("inKind");
    const label = {bank_statement:"Номер банківського рахунку", receipt:"Номер файлу з журналу"}[kind];
    show("inTargetLabel",!!label);
    display("inTargetName",label ? label+" в ERP" : "");
    $("inTarget").required = !!label;
    $("inTarget").value = "";
    $("inputFile").accept = kind==="tax" ? ".zip" : ".json";
    $("inputFile").value = "";
    display("inHint",hints[kind] || "");
  }
  function exportFields() {
    const kind = value("outKind");
    display("outTargetName",(targets[kind] || "Номер запису")+" в ERP");
    $("outTarget").value = "";
    display("outHint",kind==="payment" ?
      "Підготуйте JSON підтвердженого платежу. Файл призначено для звірки без переказу коштів." :
      "Вкажіть внутрішній номер запису в ERP. Копію у форматі JSON можна завантажити з журналу.");
  }
  $("inKind").onchange = importFields;
  $("outKind").onchange = exportFields;
  function clearCompany() {
    $("details").close();
    $("repeat").close();
    show("history",false);
    $("attempts").replaceChildren();
    revoke();
    keys.clear();
    pages.filePages = pages.deliveryPages = 0;
    status = opened = retryId = companyId = null;
    choose("activity");
    show("companyArea",false);
    for (const id of ["importForm","exportForm","verifyForm","sendForm"]) $(id).reset();
    for (const id of ["flow","search","findDelivery"]) $(id).value = "";
    for (const id of ["inKind","outKind","kind","key","channel","deliveryState","metrics","files","deliveries",
      "filePages","deliveryPages","facts","fileTitle","caption","retryText","inHint","outHint"]) display(id,"");
    $("refresh").disabled = !value("company");
  }
  async function refresh() {
    const data = await api(prefix()+"/status");
    check(data.company_id === companyId && companyId === Number(value("company")) && data.official === false &&
      [data.exports,data.imports,data.channels,data.keys,data.files,data.deliveries].every(Array.isArray) &&
      [...data.exports,...data.imports].every(k=>Object.hasOwn(kinds,k)) &&
      data.channels.every(c=>Object.hasOwn(channels,c.code)) &&
      data.files.every(f=>valid(f.id) && Object.hasOwn(kinds,f.kind) && Object.hasOwn(flows,f.flow) &&
        /^[a-f0-9]{64}$/.test(f.sha256)) &&
      data.deliveries.every(r=>valid(r.id) && Object.hasOwn(states,r.status) && Object.hasOwn(channels,r.channel)));
    const priorKind = value("kind"), priorState = value("deliveryState");
    status = data;
    display("caption",data.company_name);
    options("kind",[["","Усі типи"],...toOptions([...new Set(data.files.map(r=>r.kind))])]);
    if (data.files.some(f=>f.kind===priorKind)) $("kind").value = priorKind;
    options("deliveryState",[["","Усі стани"],...Object.entries(states)]);
    $("deliveryState").value = priorState;
    options("key",[["","Оберіть ключ партнера"],...data.keys.map(k=>[k.code,k.label])]);
    show("deliveryTab",data.can_send);
    if (!data.can_send && !$("delivery").hidden) choose("activity");
    options("inKind",toOptions(data.imports));
    options("outKind",toOptions(data.exports));
    const available = !!(data.imports.length || data.exports.length);
    show("new",available);
    show("prepareTab",available);
    if (!available && !$("prepare").hidden) choose("activity");
    show("importForm",!!data.imports.length);
    show("exportForm",!!data.exports.length);
    importFields();
    exportFields();
    metrics();
    files();
    deliveries();
    show("companyArea",true);
  }
  async function switchCompany() {
    clearCompany();
    if (!value("company")) return;
    companyId = Number(value("company"));
    check(valid(companyId));
    await refresh();
  }
  $("refresh").onclick = () => run(async()=>{
    try {
      if (!status) return switchCompany();
      await refresh();
    } catch (error) {
      clearCompany();
      throw error;
    }
    return "Дані оновлено.";
  });
  async function write(path,body) {
    const turn = controller;
    const url = prefix() + path;
    // Keep only a digest and its retry key in memory if a response is lost.
    const hash = await crypto.subtle.digest("SHA-256",new TextEncoder().encode(JSON.stringify([url,body])));
    if (controller !== turn) return;
    const fingerprint = hex(new Uint8Array(hash));
    if (!keys.has(fingerprint)) keys.set(fingerprint,hex(crypto.getRandomValues(new Uint8Array(16))));
    const row = await api(url,{...body,request_key:keys.get(fingerprint)});
    if (controller !== turn) return;
    keys.delete(fingerprint);
    if (path === "/files" || path === "/verify") {
      $("kind").value = $("flow").value = $("search").value = "";
      pages.filePages = 0;
      choose("activity");
    } else {
      $("deliveryState").value = $("findDelivery").value = "";
      pages.deliveryPages = 0;
      choose("delivery");
    }
    try {await refresh();}
    catch {
      if (controller === turn) clearCompany();
      throw new Problem("Запит збережено. Оновіть дані, щоб перевірити результат.");
    }
    if (path === "/files" && row.kind === "receipt" && Object.hasOwn(outcomes,row.receipt_state))
      return "Внутрішня квитанція №"+row.id+". Відповідь партнера — "+outcomes[row.receipt_state].toLowerCase()+".";
    if (path === "/files") return "Файл №"+row.id+" збережено у журналі обміну.";
    if (path === "/verify") return row.verified ?
      "Підпис Ed25519 перевірено." : "Перевірте стан підпису в журналі.";
    return "Перевірте доставку сповіщення №"+row.id+" у списку.";
  }
  async function fileWrite(path,field,data) {
    const turn = controller;
    const file = $(field).files[0];
    const signed = path==="/verify";
    check(file && (signed ? file.size===64 : file.size>0 && file.size<=640*1024),
      signed ? "Оберіть відокремлений підпис Ed25519 довжиною 64 байти." :
        "Оберіть непорожній файл розміром до 640 КіБ.");
    const bytes = new Uint8Array(await file.arrayBuffer());
    if (controller !== turn) return;
    let str = "";
    for (let offset=0;offset<bytes.length;offset+=8192)
      str += String.fromCharCode(...bytes.subarray(offset,offset+8192));
    return write(path,{...data,[signed ? "signature":"content"]:btoa(str)});
  }
  $("importForm").onsubmit = event=>{
    event.preventDefault();
    run(()=>{
      const body = {flow:"import",kind:value("inKind")};
      if ($("inTarget").required) {
        body.target_id = Number(value("inTarget"));
        check(valid(body.target_id),"Перевірте внутрішній номер в ERP.");
      }
      return fileWrite("/files","inputFile",body);
    });
  };
  $("exportForm").onsubmit = event=>{
    event.preventDefault();
    run(()=>{
      const target_id = Number(value("outTarget"));
      check(valid(target_id),"Перевірте внутрішній номер в ERP.");
      return write("/files",{flow:"export",kind:value("outKind"),target_id});
    });
  };
  $("verifyForm").onsubmit = event=>{
    event.preventDefault();
    $("details").close();
    run(()=>fileWrite("/verify","sig",{file_id:opened.id,key_id:value("key")}));
  };
  $("sendForm").onsubmit = event=>{
    event.preventDefault();
    $("details").close();
    run(()=>write("/send",{file_id:opened.id,channel:value("channel")}));
  };
  choose("activity");
})();

(() => {
  "use strict";
  const $ = id => document.getElementById(id);
  const screens = ["home", "company", "owner", "review"];
  const steps = [...$("steps").children];
  const reopen = "Відкрийте програму «ERP» ще раз, щоб почати новий сеанс.";
  const read = id => $(id).value.trim();
  let key = location.hash.slice(1);
  history.replaceState(null, "", "/");
  let busy = false;
  let demoAvailable = false;

  function conceal() {
    $("password").type = $("confirmation").type = $("show").checked ? "text" : "password";
  }
  function forgetPassword() {
    $("review").reset();
    conceal();
  }
  function switchTo(id) {
    const index = screens.indexOf(id);
    for (const screen of screens) $(screen).hidden = screen !== id;
    $("steps").hidden = index < 1;
    steps.forEach((step, i) => {
      if (i + 1 === index) step.setAttribute("aria-current", "step");
      else step.removeAttribute("aria-current");
      step.classList.toggle("done", i + 1 < index);
    });
    $("error").textContent = "";
    $("status").textContent = "";
    if (id) {
      $(id).querySelector("h1").focus({preventScroll:true});
      window.scrollTo(0, 0);
    }
  }
  function lock() {
    key = "";
    for (const form of document.forms) form.reset();
    forgetPassword();
    for (const row of document.querySelectorAll("dd")) row.textContent = "";
    switchTo(null);
    $("error").textContent = reopen;
  }
  function wait(message) {
    busy = !!message;
    for (const control of document.querySelectorAll("button,input,select")) control.disabled = busy;
    $("demo").disabled = busy || !demoAvailable;
    $("status").textContent = message;
  }
  function home(state) {
    $("start").hidden = state.configured;
    $("open").hidden = !state.configured;
    $("home").querySelector("h1").textContent = state.configured ? "Ваше підприємство вже створено" : "З чого почнемо?";
    demoAvailable = state.demo;
    $("demo-detail").textContent = state.demo ? "Спробуйте ERP на тестових даних." : "Демоверсія зараз недоступна.";
    switchTo("home");
    wait("");
  }

  class ServiceError extends Error {}
  async function request(path, data) {
    const headers = {"X-ERP-Setup": key};
    const options = {headers, mode:"same-origin", credentials:"omit", cache:"no-store", redirect:"error"};
    if (data !== undefined) {
      headers["Content-Type"] = "application/json";
      options.method = "POST";
      options.body = JSON.stringify(data);
    }
    const response = await fetch(path, options);
    const result = await response.json();
    if (!response.ok || result.error) {
      if (typeof result.error === "string" && result.error) throw new ServiceError(result.error);
      throw new Error();
    }
    return result;
  }
  async function status() {
    const state = await request("/status");
    if (typeof state.configured !== "boolean" || typeof state.demo !== "boolean") throw new Error();
    return state;
  }
  async function launch(path, data = {}) {
    if (busy || !key) return;
    $("error").textContent = "";
    wait(path === "/setup" ? "Створюємо підприємство. Зачекайте, поки відкриється вхід…" : "Відкриваємо ERP…");
    try {
      const result = await request(path, data);
      if (!key) return;
      if (typeof result.url !== "string" || !/^http:\/\/127\.0\.0\.1:[0-9]+\/app$/.test(result.url)) throw new Error();
      forgetPassword();
      location.replace(result.url);
    } catch (error) {
      if (!key) return;
      let message = error instanceof ServiceError ? error.message : "Не вдалося відкрити ERP. Спробуйте ще раз.";
      // A lost response can follow a successful commit. Never repeat setup automatically.
      if (path === "/setup") {
        forgetPassword();
        try {
          const state = await status();
          if (!key) return;
          if (state.configured) {
            home(state);
            message = "Підприємство збережено. Натисніть «Увійти до ERP», щоб відкрити вхід.";
          }
        } catch {
          lock();
          return;
        }
      }
      wait("");
      $("error").textContent = message;
    }
  }

  function clear(input) {
    if (input.hasAttribute("aria-invalid")) {
      input.removeAttribute("aria-invalid");
      input.removeAttribute("aria-errormessage");
      $(input.id + "-error").remove();
    }
  }
  function invalid(input, message) {
    const warning = document.createElement("small");
    warning.id = input.id + "-error";
    warning.className = "invalid";
    warning.textContent = message;
    warning.setAttribute("role", "alert");
    input.setAttribute("aria-invalid", "true");
    input.setAttribute("aria-errormessage", warning.id);
    input.after(warning);
  }
  function validate(form) {
    for (const input of form.querySelectorAll("input")) {
      clear(input);
      if (input.required && !input.value.trim()) invalid(input, "Заповніть це поле.");
      else if (input.id === "edrpou" && !input.validity.valid) invalid(input, "Введіть 8 цифр ЄДРПОУ.");
      else if (input.id === "vat_number" && !input.validity.valid) invalid(input, "Введіть від 1 до 20 цифр.");
      else if (input.id === "email" && (!input.validity.valid || !/^[^@\s]+@[^@\s]+\.[^@\s]+$/.test(input.value))) {
        invalid(input, "Перевірте адресу електронної пошти.");
      } else if (input.id === "password" && Array.from(input.value.trim()).length < 12) {
        invalid(input, "Введіть щонайменше 12 символів без урахування крайніх пробілів.");
      } else if (input.id === "password" && Array.from(input.value).length > 256) {
        invalid(input, "Пароль може містити до 256 символів.");
      } else if (input.id === "confirmation" && input.value !== $("password").value) {
        invalid(input, "Паролі не збігаються.");
      }
    }
    const problem = form.querySelector("[aria-invalid]");
    if (problem) problem.focus();
    return !problem;
  }

  for (const form of document.forms) {
    form.addEventListener("input", e => {
      clear(e.target);
      if (e.target === $("password")) clear($("confirmation"));
      $("error").textContent = "";
    });
    form.addEventListener("submit", e => {
      e.preventDefault();
      if (busy || form.hidden || !key || !validate(form)) return;
      if (form.id === "company") {
        switchTo("owner");
      } else if (form.id === "owner") {
        $("company-summary").textContent = read("name");
        $("code-summary").textContent = read("edrpou");
        $("vat-summary").textContent = read("vat_number") || "Не вказано";
        $("day-summary").textContent = read("salary_payment_day") + " число";
        $("owner-summary").textContent = read("first_name") + " " + read("last_name");
        $("email-summary").textContent = read("email");
        switchTo("review");
      } else {
        const company = {name:read("name"), edrpou:read("edrpou"), salary_payment_day:Number(read("salary_payment_day"))};
        if (read("vat_number")) company.vat_number = read("vat_number");
        const owner = {first_name:read("first_name"), last_name:read("last_name"), email:read("email")};
        launch("/setup", {company, owner, password:$("password").value, confirmation:$("confirmation").value});
      }
    });
  }
  $("start").onclick = () => switchTo("company");
  $("open").onclick = () => launch("/open");
  $("demo").onclick = () => launch("/demo");
  $("show").onchange = conceal;
  for (const [index, screen] of screens.entries()) {
    if (!index) continue;
    $(screen + "-back").onclick = () => {
      for (const input of $(screen).querySelectorAll("input")) clear(input);
      if (screen === "review") forgetPassword();
      switchTo(screens[index - 1]);
    };
  }
  window.addEventListener("pagehide", lock);
  if (!key) lock();
  else {
    wait("Перевіряємо налаштування…");
    status().then(state => { if (key) home(state); }).catch(lock);
  }
})();

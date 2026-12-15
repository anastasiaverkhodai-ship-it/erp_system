import {$,el,btn} from "./desk_ui.js";

const alphabet="ABCDEFGHIJKLMNOPQRSTUVWXYZ234567";

// Twenty uniformly random bytes encode as exactly 32 unpadded base32 characters.
export function newSecret() {
  let bits=0, value=0, result="";
  for(const byte of crypto.getRandomValues(new Uint8Array(20))) {
    value=(value<<8)|byte;
    bits+=8;
    while(bits>=5) {
      bits-=5;
      result+=alphabet[(value>>>bits)&31];
    }
  }
  return result;
}

function field(id,title,props={}) {
  const input=Object.assign(el("input"),{id,required:true,autocomplete:"off"},props);
  return el("label","",title,input);
}

export function otpField(prefix) {
  return field(prefix+"-otp","Код із застосунку",{
    autocomplete:"one-time-code",inputMode:"numeric",pattern:"[0-9]{6}",maxLength:6,placeholder:"6 цифр"
  });
}

export function authenticator(prefix) {
  const input=Object.assign(el("textarea","auth-secret"),{
    readOnly:true,spellcheck:false,autocapitalize:"none",autocomplete:"off",id:prefix+"-secret",rows:2
  });
  const label=el("label","","Ключ для налаштування",input);
  input.onclick=()=>input.select();
  return el("section","auth-setup",
    el("h2","","Захист входу"),
    el("p","muted","У Google або Microsoft Authenticator додайте обліковий запис вручну. Назвіть його «ERP» та введіть ключ нижче."),
    label,
    el("p","muted","Виберіть код за часом (TOTP, SHA-1, 6 цифр, 30 секунд). Ключ видно лише під час налаштування. Не передавайте його іншим."),
    otpField(prefix));
}

export const enrolled="Доступ активовано. Зачекайте, поки в застосунку з’явиться наступний код, і введіть його разом із поштою та паролем.";

function formForOwner() {
  const password={type:"password",autocomplete:"new-password",minLength:12,maxLength:256};
  const form=el("form","cloud-setup");
  form.id="cloud-setup";
  form.method="post";
  const msg=el("p","error");
  msg.id="cloud-error";
  msg.setAttribute("role","alert");
  form.append(
    el("p","muted","Налаштуйте спільну базу. Після створення підприємства ви зможете запрошувати працівників і визначати їхні права."),
    el("div","cloud-columns",
      el("section","cloud-fields",
        el("h2","","Підприємство"),
        field("cloud-company","Назва підприємства",{maxLength:255}),
        el("div","cloud-pair",
          field("cloud-edrpou","ЄДРПОУ",{inputMode:"numeric",pattern:"[0-9]{8}",maxLength:8,placeholder:"8 цифр"}),
          field("cloud-day","День виплати зарплати",{type:"number",min:"1",max:"7",placeholder:"1–7"})),
        field("cloud-vat","ІПН платника ПДВ · за наявності",{required:false,inputMode:"numeric",pattern:"[0-9]{1,20}",maxLength:20}),
        el("p","muted","Для початку обрано загальний план рахунків № 291 і метод FIFO."),
        el("h2","","Адміністратор"),
        el("div","cloud-pair",
          field("cloud-first","Ім’я",{maxLength:100}),field("cloud-last","Прізвище",{maxLength:100})),
        field("cloud-email","Пошта для входу",{type:"email",maxLength:254,autocomplete:"username"}),
        field("cloud-password","Пароль · від 12 символів",password),
        field("cloud-confirm","Повторіть пароль",password)),
      el("section","cloud-fields",
        el("h2","","Доступ до сервера"),
        field("cloud-key","Ключ першого запуску",{type:"password",minLength:32,autocomplete:"off"}),
        el("p","muted","Цей ключ видає відповідальний за налаштування сервера. Він потрібен лише для створення підприємства."),
        authenticator("cloud"),msg,
        Object.assign(el("button","primary","Створити підприємство"),{type:"submit",id:"cloud-submit"}))));
  return form;
}

export function cloudEntry(request) {
  if(document.body.dataset.cloud!=="enabled") return;
  const card=document.querySelector(".signin");
  const title=$("entry-title"), status=$("entry-status"), login=$("login"), open=$("team-accept");
  $("login-error").before(otpField("login"));
  login.hidden=open.hidden=true;
  const pending=el("div","cloud-status");
  card.append(pending);
  function showLogin(email="") {
    title.textContent="Вхід до системи";
    card.classList.remove("cloud-start");
    login.hidden=open.hidden=false;
    login.querySelector("button").disabled=false;
    pending.remove();
    $("email").value=email;
    $(email?"password":"email").focus();
  }
  function setup() {
    title.textContent="Перше налаштування ERP";
    card.classList.add("cloud-start");
    const form=formForOwner();
    pending.replaceChildren(form);
    const send=$("cloud-submit"),msg=$("cloud-error");
    $("cloud-secret").value=newSecret();
    const value=id=>$("cloud-"+id).value.trim();
    const clear=()=>{form.reset();$("cloud-secret").value="";};
    const leave=()=>{clear();form.remove();};
    window.addEventListener("pagehide",leave,{once:true});
    form.onsubmit=async e=>{
      e.preventDefault();
      if(send.disabled) return;
      const password=$("cloud-password").value;
      const confirmation=$("cloud-confirm").value;
      const owner={first_name:value("first"),last_name:value("last"),email:value("email")};
      const company={name:value("company"),edrpou:value("edrpou"),salary_payment_day:Number(value("day"))};
      if(value("vat")) company.vat_number=value("vat");
      if(!owner.first_name || !owner.last_name || !company.name) {msg.textContent="Вкажіть назву, ім’я та прізвище.";return;}
      if(password.trim().length<12) {msg.textContent="Пароль має містити щонайменше 12 символів.";return;}
      if(password!==confirmation) {msg.textContent="Паролі не збігаються.";return;}
      send.disabled=true;
      send.textContent="Створюємо підприємство…";
      msg.textContent="";
      try {
        const data=await request("/cloud/setup","POST",{company,owner,password,confirmation,
          setup_key:value("key"),otp_secret:value("secret"),otp:value("otp")});
        if(!form.isConnected) return;
        if(!data?.ok) throw new Error("Не вдалося підтвердити створення підприємства.");
        window.removeEventListener("pagehide",leave);
        leave();
        showLogin(owner.email);
        status.textContent=enrolled;
      } catch(err) {
        if(!form.isConnected) return;
        $("cloud-otp").value="";
        msg.textContent=err.status===400?"Перевірте ключ першого запуску й поточний код із застосунку.":
          err.status===409?"Підприємство вже створене. Оновіть сторінку для входу.":
          err.uncertain?"Оновіть сторінку та перевірте, чи створено підприємство.":err.message;
        send.disabled=!!err.uncertain || err.status===409;
        send.textContent="Створити підприємство";
      }
    };
  }
  async function check() {
    title.textContent="Підключення до ERP";
    pending.replaceChildren(el("p","muted","Перевіряємо стан підприємства…"));
    try {
      const state=await request("/cloud/state");
      if(state.configured===true) showLogin();
      else if(state.configured===false) setup();
      else throw new Error();
    } catch {
      pending.replaceChildren(el("p","error","Не вдалося перевірити стан підприємства."),btn("Повторити",check));
    }
  }
  window.addEventListener("pageshow",event=>{
    if(event.persisted && pending.isConnected) {
      login.hidden=open.hidden=true;
      check();
    }
  });
  check();
}

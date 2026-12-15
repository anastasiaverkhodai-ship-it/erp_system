import {$,el,btn,icon,modal,close,dateText,loading,message} from "./desk_ui.js";
import {authenticator,enrolled,newSecret} from "./desk_cloud.js";
import {renderNetwork} from "./desk_network.js";

function field(id,title,props) {
  const input=Object.assign(el("input"),{id,required:true,autocomplete:"off"},props);
  return el("label","",title,input);
}

function submitButton(id,title) {
  return Object.assign(el("button","primary",title),{type:"submit",id});
}

function alert() {
  const msg=el("p","error span");
  msg.setAttribute("role","alert");
  return msg;
}

// Activation is a separate, unauthenticated POST. Keep the token out of links and browser history.
export function activation(request,busy) {
  if(document.body.dataset.team!=="enabled") return ()=>{};
  const cloud=document.body.dataset.cloud==="enabled";
  const login=$("login"), status=$("entry-status"), title=$("entry-title");
  const msg=alert();
  const open=btn("Прийняти запрошення",()=>{if(!busy()) show(true);},"team-open","users");
  open.id="team-accept";
  const send=submitButton("accept-submit","Зберегти пароль");
  const back=btn("Повернутися до входу",()=>show(false));
  const password={type:"password",autocomplete:"new-password",minLength:12,maxLength:256};
  const form=el("form","team-activation",
    el("p","muted","Введіть пошту із запрошення та одноразовий код від адміністратора. Для відновлення доступу використайте новий код."),
    field("accept-email","Робоча пошта",{type:"email",autocomplete:"username",maxLength:254}),
    field("accept-code","Одноразовий код",{autocomplete:cloud?"off":"one-time-code",spellcheck:false,autocapitalize:"none",maxLength:128}),
    field("accept-password","Новий пароль · від 12 символів",password),
    field("accept-confirm","Повторіть пароль",password),cloud?authenticator("accept"):null,msg,send,back);
  form.hidden=true;
  form.method="post";
  login.after(open,form);
  let generation=0;
  function show(active,email="") {
    generation++;
    const address=email||$("email").value;
    form.reset();
    if(cloud) $("accept-secret").value=active?newSecret():"";
    send.disabled=back.disabled=false;
    login.reset();
    msg.textContent=$("login-error").textContent=status.textContent="";
    login.hidden=open.hidden=active;
    form.hidden=!active;
    title.textContent=active?"Активація доступу":"Вхід до системи";
    const user=$(active?"accept-email":"email");
    user.value=address;
    if(!$("entry").hidden) user.focus();
  }
  form.onsubmit=async e=>{
    e.preventDefault();
    if(send.disabled || form.hidden) return;
    const run=generation;
    const email=$("accept-email").value.trim();
    const code=$("accept-code").value.trim();
    const password=$("accept-password").value;
    const confirmation=$("accept-confirm").value;
    if(!code) {msg.textContent="Введіть одноразовий код.";return;}
    if(password.trim().length<12) {msg.textContent="Пароль має містити щонайменше 12 символів.";return;}
    if(password!==confirmation) {msg.textContent="Паролі не збігаються.";return;}
    send.disabled=back.disabled=true;
    msg.textContent="";
    try {
      const data={email,code,password,confirmation};
      if(cloud) Object.assign(data,{otp_secret:$("accept-secret").value,otp:$("accept-otp").value});
      const result=await request("/team/activate","POST",data);
      if(run!==generation) return;
      if(!result?.ok) throw new Error("Не вдалося підтвердити активацію.");
      show(false,email);
      status.textContent=cloud?enrolled:"Доступ активовано. Увійдіть із новим паролем.";
      $("password").focus();
    } catch(err) {
      if(run!==generation) return;
      msg.textContent=err.uncertain?"Відповідь не надійшла. Спробуйте ввійти з новим паролем.":err.message;
      $("accept-password").value=$("accept-confirm").value="";
      if(cloud) $("accept-otp").value="";
    } finally {
      if(run===generation) send.disabled=back.disabled=false;
    }
  };
  return ()=>show(false);
}

const states={
  pending:["Очікує активації","wait"],active:["Активний","good"],
  blocked:["Заблоковано","bad"],expired:["Код прострочено","wait"]
};
const actions={
  invite:"Створено запрошення",activate:"Доступ активовано",role:"Змінено роль",
  block:"Доступ заблоковано",reissue:"Видано новий код"
};
const modules={
  companies:"Підприємство",products:"Номенклатура",counterparties:"Контрагенти",
  contracts:"Договори",trade_documents:"Торгові документи",counterparty_open_items:"Борги контрагентів",
  "trade_documents.allocations":"Розподіл за документами","trade_documents.fulfillments":"Виконання замовлень",
  warehouse:"Склад",documents:"Документи",reports:"Звіти","accounting.periods":"Облікові періоди",
  accounts:"План рахунків",journal_entries:"Проводки",accounting_rules:"Правила обліку",
  payments:"Платежі","payments.settlements":"Розрахунки за платежами"
};
const rights={
  read:"перегляд",create:"створення",update:"зміна",delete:"видалення",approve:"затвердження",
  reverse:"сторно",manage:"керування",confirm:"підтвердження",cancel:"скасування",
  fulfill:"виконання",post:"проведення"
};

function grants(roles,value) {
  const group=new Map();
  const permissions=roles.find(role=>role.name===value)?.permissions||[];
  for(const name of permissions) {
    const index=name.lastIndexOf("."), area=name.slice(0,index), right=name.slice(index+1);
    if(!group.has(area)) group.set(area,[]);
    group.get(area).push(rights[right]||right);
  }
  const details=el("details","team-grants",
    el("summary","","Дозволи ролі · "+permissions.length),
    el("dl","",...[...group].flatMap(([key,verbs])=>[
      el("dt","",modules[key]||key),el("dd","",verbs.join(", "))
    ])));
  return details;
}

function rolePicker(roles,roleName,current) {
  const input=el("select");
  input.id="team-role";
  input.required=true;
  input.add(new Option(current?"Оберіть нову роль":"Оберіть роль",""));
  for(const {name} of roles) if(name!==current) input.add(new Option(roleName(name),name));
  const info=el("div","team-info");
  input.onchange=()=>{
    if(input.value) {
      const preview=grants(roles,input.value);
      preview.open=true;
      info.replaceChildren(preview);
    } else info.replaceChildren();
  };
  return el("div","span team-picker",el("label","","Роль у підприємстві",input),info);
}

function showCode(result,email) {
  const body=modal("Одноразовий код","team-dialog");
  const code=Object.assign(el("textarea"),{id:"team-code",rows:2,readOnly:true,spellcheck:false,
    autocomplete:"off",value:result.code});
  const note=el("p","muted");
  note.setAttribute("role","status");
  const copy=btn("Скопіювати код",async()=>{
    try {
      await navigator.clipboard.writeText(code.value);
      note.textContent="Код скопійовано. Після передачі очистьте буфер обміну.";
    } catch {
      code.focus(); code.select();
      note.textContent="Скопіюйте виділений код вручну.";
    }
  },"primary");
  copy.id="team-copy";
  const done=btn("Готово",close);
  done.id="team-done";
  body.append(el("p","","Запрошення для ",el("strong","",email)),
    el("label","","Дійсний до "+dateText(result.expires_at,true)+" за Києвом",code),
    el("p","warning","Код видно лише зараз. Передайте його особисто або захищеним каналом. ERP не надсилає листа."),
    el("p","","Працівник відкриває адресу ERP, обирає «Прийняти запрошення», вводить свою пошту, цей код і задає власний пароль."),
    document.body.dataset.cloud==="enabled"?el("p","muted","Для входу потрібно налаштувати застосунок для кодів на телефоні."):null,
    note,el("div","foot",done,copy));
  code.onclick=()=>code.select();
  copy.focus();
}

function editor(ctx,path,roles,roleName,refresh,action,member) {
  const active=member?.status==="active";
  const labels={
    invite:["Запросити працівника","Створити запрошення"],
    role:["Змінити роль","Зберегти роль"],
    reissue:[active?"Відновити доступ":member?.status==="blocked"?"Повернути доступ":"Новий код","Видати новий код"],
    block:[active?"Заблокувати доступ":"Скасувати запрошення",active?"Заблокувати":"Скасувати запрошення"]
  };
  const [title,submit]=labels[action];
  const body=modal(title,"team-dialog");
  const form=el("form","entry-form");
  form.method="post";
  body.append(el("p","muted",ctx.company.name),form);
  if(action==="invite") {
    form.append(field("team-first","Ім’я",{maxLength:100}),field("team-last","Прізвище",{maxLength:100}),
      el("div","span",field("team-email","Робоча пошта",{type:"email",maxLength:254})),
      el("p","span muted","Пошта стане логіном. Працівник сам задасть пароль за одноразовим кодом."));
  } else {
    form.append(el("div","span team-person",el("strong","",member.first_name+" "+member.last_name),
      el("small","",member.email+" · "+roleName(member.role))));
  }
  if(action==="invite" || action==="role") form.append(rolePicker(roles,roleName,member?.role));
  if(action==="role") form.append(el("p","span muted","Нова роль замінить поточну. Працівнику потрібно буде ввійти знову."));
  if(action==="reissue") form.append(el("p","span warning",active?
    "Працівник одразу втратить доступ. Для повторного входу потрібно буде активувати новий код і встановити пароль.":
    "Доступ відкриється лише після активації нового коду. Усі попередні коди стануть недійсними."));
  if(action==="block") form.append(el("p","span warning",active?
    "Працівник втратить доступ до підприємства. Його документи та історія залишаться в системі.":
    "Працівник більше не зможе скористатися виданим кодом."));
  const msg=alert();
  const save=submitButton("team-submit",submit);
  if(action==="block") save.className="team-danger";
  form.append(msg,el("div","foot",btn("Назад",close),save));
  const dialog=$("dialog");
  form.onsubmit=async e=>{
    e.preventDefault();
    if(save.disabled) return;
    const data=member?{action}:{
      first_name:$("team-first").value.trim(),last_name:$("team-last").value.trim(),email:$("team-email").value.trim()
    };
    if(!member && (!data.first_name || !data.last_name)) {msg.textContent="Введіть ім’я та прізвище.";return;}
    if($("team-role")) data.role=$("team-role").value;
    const url=path+"/"+(member?member.id:"invite");
    msg.textContent="";
    save.disabled=true;
    dialog.inert=true;
    dialog.oncancel=ev=>ev.preventDefault();
    try {
      const result=await ctx.api(url,"POST",data);
      if(!body.isConnected) return;
      if(!result?.ok) throw new Error("Не вдалося підтвердити дію. Оновіть список.");
      dialog.inert=false;
      close();
      if(result.code) showCode(result,member?.email||data.email);
      refresh(actions[action]);
    } catch(err) {
      if(!body.isConnected) return;
      dialog.inert=false;
      dialog.oncancel=ev=>{ev.preventDefault();close();};
      msg.textContent=err.uncertain?"Перевірте список запрошень і за потреби видайте новий код.":
        err.status===409?"Пошта вже використовується або стан доступу змінився. Перевірте список.":err.message;
      save.disabled=!!err.uncertain;
    }
  };
  form.querySelector("input,select")?.focus();
}

function memberRow(member,roles,roleName,edit) {
  const {status,role,email}=member;
  const [title,tone]=states[status]||["Стан невідомий",""];
  const badge=el("div","team-state",el("span","badge "+tone,title));
  if(status==="pending") badge.append(el("small","","До "+dateText(member.expires_at,true)+" за Києвом"));
  const actions=el("div","team-actions");
  function add(name,label,cls="") {
    const button=btn(label,()=>edit(name,member),cls);
    button.dataset.teamAction=name;
    actions.append(button);
  }
  if(status==="active") add("role","Змінити роль");
  add("reissue",status==="active"?"Скинути пароль":status==="blocked"?"Повернути доступ":"Новий код");
  if(status!=="blocked") add("block",status==="active"?"Заблокувати":"Скасувати запрошення","team-remove");
  const row=el("tr","team-row",
    el("td","team-person",el("strong","",member.first_name+" "+member.last_name),el("small","",email)),
    el("td","team-person",el("span","",roleName(role)),grants(roles,role)),el("td","",badge),el("td","",actions));
  row.dataset.teamMember=String(member.id);
  row.dataset.teamState=status;
  return row;
}

export async function team(ctx,target,roleName) {
  const path="/companies/"+ctx.company_id+"/team";
  const list=el("div");
  const network=el("div");
  const main=el("div","team-page",list,network);
  target.replaceChildren(main);
  async function refresh(note="") {
    list.replaceChildren(loading());
    try {
      const {members,roles,events}=await ctx.api(path);
      if(!main.isConnected) return;
      function edit(action,member) {editor(ctx,path,roles,roleName,refresh,action,member);}
      const invite=btn("Запросити працівника",()=>edit("invite"),"primary","plus");
      invite.id="team-invite";
      const head=el("div","panel-head",el("h2","",icon("users"),"Працівники · "+members.length),invite);
      const card=el("section","panel team-panel",head);
      const status=el("p","team-success",note);
      status.setAttribute("role","status");
      card.append(status,el("p","muted","Ви керуєте доступом до «"+ctx.company.name+"» як адміністратор. Для кожного працівника оберіть окрему роль."));
      const owner=el("tr","team-row team-owner",
        el("td","team-person",el("strong","",ctx.me.first_name+" "+ctx.me.last_name),el("small","",ctx.me.email)),
        el("td","","Адміністратор"),el("td","",el("span","badge good","Активний")),
        el("td","muted","Ваш обліковий запис"));
      card.append(el("table","team-list",el("caption","sr","Облікові записи"),
        el("thead","sr",el("tr","",...["Користувач","Роль","Доступ","Дії"].map(v=>el("th","",v)))),
        el("tbody","",owner,...members.map(m=>memberRow(m,roles,roleName,edit)))));
      if(!members.length) {
        card.append(el("div","team-empty",el("strong","","Додайте першого працівника"),
          el("p","",ctx.cloud?"Вкажіть ім’я, пошту й роль. Передайте людині адресу ERP та окремо — код запрошення.":
            "Вкажіть ім’я, пошту й роль. Передайте код запрошення для входу на цьому Mac.")));
      }
      const history=el("details","panel team-panel team-history",el("summary","","Історія доступу"));
      history.append(el("ol","team-list",...events.map(event=>el("li","",
        el("time","",dateText(event.created_at,true)),
        el("div","team-person",el("span","",actions[event.action]||event.action),el("small","",roleName(event.role))),
        el("div","team-person",el("span","",event.email),el("small","","Виконавець · "+event.actor))))));
      list.replaceChildren(card);
      if(events.length) list.append(history);
    } catch(err) {
      if(main.isConnected) list.replaceChildren(message(err.message,btn("Оновити",()=>refresh())));
    }
  }
  await Promise.all([refresh(),Promise.resolve().then(()=>renderNetwork(ctx,network)).catch(()=>{
    if(main.isConnected) network.replaceChildren(message("Перевірте стан віддаленого доступу.",btn("Оновити",()=>ctx.go("admin","users"))));
  })]);
}

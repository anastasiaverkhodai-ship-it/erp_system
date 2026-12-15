import {el,btn,icon,loading} from "./desk_ui.js";

const stamp = value => value ? new Intl.DateTimeFormat("uk-UA",{
  dateStyle:"long", timeStyle:"medium"
}).format(new Date(value)) : "Ще немає";
const size = value => new Intl.NumberFormat("uk-UA",{maximumFractionDigits:2}).format(value/1048576)+" МіБ";

export async function copies(ctx, target) {
  const path = "/companies/"+ctx.company_id+"/office-copies";
  const main = el("section","panel office-copies");
  main.setAttribute("aria-label","Резервні копії");
  const title = el("h2","",icon("shield"),"Резервні копії підприємства");
  const note = el("p","muted",ctx.cloud?
    "Сервер створює архів щодоби під час роботи та до і після перенесення залишків. Для додаткової копії натисніть кнопку нижче.":
    "Копія створюється при першому відкритті бази, далі щодоби під час роботи та до і після перенесення залишків. Якщо ERP закрита, пропущене копіювання почнеться при наступному вході.");
  const output = el("div","copy-output");
  output.setAttribute("role","status");
  const start = btn("Створити копію зараз",()=>load(true),"primary","plus");
  start.id = "copy-create";
  const refresh = btn("Оновити",()=>load(false),"","refresh");
  const advice = ctx.cloud?el("section","panel office-copies copy-guide",
    el("h2","","Захист від втрати сервера"),
    el("p","","Архіви зберігаються на сервері. Домовтеся з відповідальним за сервер про автоматичну передачу до незалежного сховища. Ключ відновлення зберігайте окремо від архівів."),
    el("p","muted","Регулярно перевіряйте вільне місце й відновлення даних на окремій базі. Ключ і архіви не передаються через браузер.")):
    el("section","panel office-copies copy-guide",
    el("h2","","Захист від втрати комп’ютера"),
    el("p","","Архіви зберігаються на цьому Mac. Для відновлення на іншому пристрої знадобляться архів і окремий ключ."),
    el("ol","",
      el("li","","Натисніть правою кнопкою іконку ERP у Dock. Оберіть «Показати резервні копії». Скопіюйте останній файл .erpbackup на окремий носій."),
      el("li","","У тому ж меню оберіть «Показати ключ відновлення». Збережіть копію recovery.key окремо від архівів у захищеному місці. Оригінал залиште на Mac.")),
    el("p","muted","Ключ і архіви не передаються через браузер. Старі копії не видаляються автоматично. Стежте за вільним місцем."));
  main.append(title,note,output,el("div","copy-buttons",start,refresh));
  target.replaceChildren(main,advice);
  async function load(create) {
    if(start.disabled) return;
    start.disabled = refresh.disabled = true;
    output.replaceChildren(loading(), el("span","",create?"Створюємо й перевіряємо архів…":"Перевіряємо останню копію…"));
    try {
      const data = create ? await ctx.api(path,"POST",{}) : await ctx.api(path);
      if(!target.isConnected) return;
      const stats = el("dl","copy-stats");
      for(const [label,value] of [
        ["Остання перевірена копія",stamp(data.last_at)],
        ["Наступна планова копія",data.next_at?stamp(data.next_at):"При доступній базі"],
        ["Кількість архівів",String(data.count)],
        ["Розмір останнього архіву",data.count?size(data.bytes):"—"]
      ]) stats.append(el("div","",el("dt","muted",label),el("dd","",value)));
      const headline = data.failed ? "Остання спроба не вдалася. Перевірте вільне місце й створіть копію ще раз."
        : data.count ? (create?"Копію створено й перевірено":"Останній архів перевірено") : "Підтверджених копій ще немає";
      const result = el("p",data.failed||!data.count?"warning":"copy-ok",headline);
      result.id = "copy-state";
      stats.dataset.copies = String(data.count);
      output.replaceChildren(result,stats);
      if(data.count) {
        const details = el("details","",el("summary","","Файл і контрольна сума"),
          el("p","",data.filename),el("p","","SHA-256 · "+data.sha256));
        output.append(details);
      }
    } catch {
      output.replaceChildren(el("p","warning","Немає підтвердження копії. Перевірте вільне місце, наявність ключа та знову натисніть «Оновити». Не видаляйте попередні архіви."));
    } finally {
      start.disabled = refresh.disabled = false;
    }
  }
  await load(false);
}

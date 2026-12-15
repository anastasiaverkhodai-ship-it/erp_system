import {el,btn} from "./desk_ui.js";

export function renderNetwork(ctx, target) {
  const panel=el("section","panel team-address",el("h2","",ctx.cloud?"Адреса для входу":"Локальна база на цьому Mac"));
  if(ctx.cloud) {
    const link=new URL("/app",window.location.origin);
    const field=el("input");
    field.readOnly=true;
    field.setAttribute("aria-label","Адреса для працівників");
    field.value=link.href;
    const hint=el("p","muted","Надішліть працівнику адресу. Одноразовий код передайте окремо.");
    const copy=btn("Скопіювати адресу",async()=>{
      try {
        await navigator.clipboard.writeText(link.href);
        hint.textContent="Адресу скопійовано. Передайте код окремо.";
      } catch {
        field.focus();
        field.select();
        hint.textContent="Виділену адресу можна скопіювати вручну.";
      }
    });
    panel.append(el("div","team-address-row",field,copy),hint);
  } else {
    panel.append(el("p","muted","Створені тут облікові записи діють лише в цій локальній базі. Для роботи через інтернет відкрийте спільну серверну ERP й запросіть колег там. Дані між двома базами не синхронізуються."));
  }
  target.replaceChildren(panel);
}

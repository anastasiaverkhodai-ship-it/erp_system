import {team} from "./desk_team.js";
import {copies} from "./desk_copies.js";

const titles={
  admin:"Адміністратор", director:"Директор", accountant:"Бухгалтер", manager:"Менеджер",
  seller:"Менеджер з продажу", hr_manager:"Кадровик", payroll_deduction_rule_author:"Автор правил утримання",
  payroll_deduction_rule_reviewer:"Рецензент утримань",p13_review_manager:"Керівник перевірки",
  p13_review_observer:"Спостерігач",p13_review_oral:"Усні рішення",p13_review_written:"Письмові рішення"
};
export const roleName=k=>Object.hasOwn(titles,k)?titles[k]:k;
const valuation={fifo:"ФІФО",weighted_average_moving:"Ковзна середньозважена",
  weighted_average_periodic:"Періодична середньозважена",identified_cost:"Ідентифікована собівартість",
  standard_cost:"Нормативні затрати",retail_price:"Ціни продажу"};
const chart={general_291:"Загальний № 291",simplified_186:"Спрощений № 186"};
function details(c={}) {
  return [
    {name:"name",label:"Назва підприємства",required:true,maxLength:255,value:c.name},
    {name:"edrpou",label:"Код ЄДРПОУ",pattern:"[0-9]{8}",maxLength:8,value:c.edrpou,required:!!c.edrpou},
    {name:"vat_number",label:"ІПН платника ПДВ",maxLength:20,value:c.vat_number,required:!!c.vat_number},
    {name:"salary_payment_day",label:"День виплати зарплати",type:"integer",min:1,max:7,required:true,value:c.salary_payment_day||7},
  ];
}
export const newCompany={
  title:"Нове підприємство",path:"/companies/",fields:[...details(),
    {name:"chart_of_accounts_template",label:"План рахунків",type:"select",options:Object.entries(chart),required:true,value:"general_291"},
    {name:"inventory_valuation_method",label:"Оцінка запасів",type:"select",options:Object.entries(valuation),required:true,value:"fifo"}],
  confirm:v=>"Створити підприємство «"+v.name+"» з планом рахунків «"+chart[v.chart_of_accounts_template]+"»?"
};
export function admin(ctx) {
  const users="/companies/{company_id}/users/";
  const report=["reports.read","journal_entries.read"];
  const companyEdit={
    title:"Змінити реквізити",path:"/companies/{company_id}",method:"PATCH",permission:"companies.update",
    fields:details(ctx.company), refresh:true,confirm:(_,c)=>"Оновити реквізити підприємства «"+c.company.name+"»?"
  };
  const views=[
    {key:"company",title:"Підприємство",local:c=>[c.company],
      columns:[["name","Підприємство"],["edrpou","ЄДРПОУ"],["vat_number","ІПН платника ПДВ"],
        ["salary_payment_day","День виплати"],["inventory_valuation_method","Запаси",valuation],
        ["chart_of_accounts_template","План рахунків",chart]],
      create:companyEdit},
    ctx.team_admin ? {key:"users",title:"Користувачі",permission:"users.create",render:(c,t)=>team(c,t,roleName)} :
    {key:"users",title:"Користувачі",permission:"users.read",path:users,
      columns:[[(u)=>u.first_name+" "+u.last_name,"Ім’я"],["email","Електронна пошта"],
        [u=>u.roles.map(roleName).join(", "),"Ролі"],["is_active","Активність",{true:"Активно",false:"Неактивно"}]],
      create:ctx.assignable.length?{title:"Надати роль",permission:"users.create",path:users,
        hint:"Оберіть роль для зареєстрованого користувача. Наявні ролі збережуться.",
        fields:[{name:"email",type:"email",label:"Робоча пошта",required:true},
          {name:"role",type:"select",label:"Роль",required:true,options:ctx.assignable.map(r=>[r,roleName(r)])}],
        refresh:true,submit:"Надати роль",confirm:(v,c)=>"Надати роль «"+roleName(v.role)+"» користувачу "+v.email+" у "+c.company.name+"?"
      }:null},
    {key:"rights",title:"Мої права",local:c=>c.permissions.map(code=>({code})),
      columns:[["code","Код дозволу"]], hint:"Ролі підприємства · "+(ctx.roles.map(roleName).join(", ")||"ще не призначено")},
  ];
  if(ctx.office_copies && ctx.roles.includes("admin")) views.push(
    {key:"copies",title:"Резервні копії",permission:"companies.update",render:copies});
  const reviews=["mapping_review.read","mapping_review.policy"];
  if(ctx.permissions.some(k=>reviews.includes(k))) views.push({key:"review",title:"Погодження",
    links:[["Журнал рішень","/api/v1/companies/{company_id}/payroll-mapping-review/panel"]]});
  return [
    {key:"services",title:"Сервіси",group:"Система",icon:"swap",views:[
      {key:"panels",title:"Окремі панелі",permission:report,hint:"Панель відкриється в новій вкладці. Увійдіть у ній та звірте підприємство.",
        links:[["Обмін файлами","/api/v1/exchange/panel"],["Внутрішній контроль","/api/v1/control/panel"],
          ["Казначейство","/api/v1/treasury/panel"],["Валютні операції","/api/v1/fx/panel"]]},
    ]},
    {key:"admin",title:"Налаштування",group:"Система",icon:"settings",views}
  ];
}

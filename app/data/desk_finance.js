// Модулі 22.4. Показуємо серверні суми, статуси та зауваження без перерахунку в браузері.
const company = "/companies/{company_id}/";
const read = "journal_entries.read";
const create = "journal_entries.create";
const reports = ["reports.read", read];
const hr = "employees.read";
const manageHR = "employees.manage";
const journal = company + "journal-entries";
const assets = company + "fixed-assets";
const periods = company + "payroll-periods";
const employees = company + "employees";
const accountingPeriods = company + "accounting-periods/";
const fullname = r => [r.last_name, r.first_name, r.middle_name].filter(Boolean).join(" ");
const named = r => r.code + " · " + r.name;
const active = rows => rows.filter(r => r.is_active);
const postable = (name, label) => ({name, label, type:"select", lookup:"postableAccounts", required:true});
const span = [
  {name:"date_from", label:"Від", type:"date", required:true},
  {name:"date_to", label:"До", type:"date", required:true},
];
const month = {name:"period", label:"Місяць", type:"month", required:true, placeholder:"РРРР-ММ"};
const created = ["created_at", "Створено", "datetime"];
const status = {draft:"Чернетка", posted:"Проведено", reversed:"Сторновано", missing:"Запис відсутній"};
const direction = {input:"Вхідна", output:"Вихідна"};
const depreciation = {
  straight_line:"Прямолінійний", diminishing_balance:"Зменшення залишкової вартості",
  double_diminishing_balance:"Прискорене зменшення залишкової вартості",
  cumulative:"Кумулятивний", production:"Виробничий",
};
const payrollIssues = {
  calculation_missing:"Немає розрахунку", statutory_result_missing:"Немає розрахунку податків",
  accrual_not_posted:"Нарахування не проведено", statutory_result_mismatch:"Розбіжність у податках",
  payout_currency_mismatch:"Різні валюти виплати", advance_currency_mismatch:"Різні валюти авансу",
  deduction_result_mismatch:"Розбіжність в утриманнях", deduction_not_posted:"Утримання не проведено",
  deduction_result_missing:"Немає розрахунку утримань", paid_exceeds_recognized_net:"Перевищення виплати",
  reserved_exceeds_net:"Перевищення резерву",
};

export const financeLookups = {
  accounts:{path:company+"accounts/", permission:"accounts.read", label:named},
  employees:{path:employees, permission:hr, label:r => r.employee_number+" · "+fullname(r)},
  payrollPeriods:{path:periods, permission:hr, label:r => String(r.month).padStart(2,"0")+"."+r.year},
  assetGroups:{path:assets+"/groups", permission:read, label:named, rows:active},
  locations:{path:assets+"/locations", permission:read, label:named, rows:active},
  responsiblePersons:{path:assets+"/responsible-persons", permission:read, label:r => r.display_name, rows:active},
};

function periodBody({period}) {
  if (!/^\d{4}-(0[1-9]|1[0-2])$/.test(period) || period.startsWith("0000")) {
    throw new Error("Укажіть місяць у форматі РРРР-ММ.");
  }
  const [year, month] = period.split("-").map(Number);
  return {year, month};
}

function payrollBody(values) {
  const {year, month} = periodBody(values);
  const end = new Date(values.period+"-01T00:00:00Z");
  end.setUTCMonth(month, 0);
  return {year, month, start_date:values.period+"-01", end_date:end.toISOString().slice(0,10)};
}

function cents(value) {
  // Числа Numeric(18,2) не проходять через Number навіть під час порівняння.
  if (typeof value !== "string" || !/^\d{1,16}(\.\d{1,2})?$/.test(value)) {
    throw new Error("Укажіть невід’ємну суму до 16 цифр і не більше двох знаків після коми.");
  }
  const [whole, fraction=""] = value.split(".");
  return BigInt(whole + fraction.padEnd(2,"0"));
}

const ledger = {
  key:"ledger", title:"Бухгалтерія", group:"Облік", icon:"ledger", views:[
    {
      key:"journal", title:"Журнал проводок", permission:read, path:journal,
      rows:entries => entries.flatMap(entry => entry.lines.map(line => ({
        ...line, entry:entry.id, date:entry.entry_date, status:entry.status,
        text:line.description || entry.description,
      }))),
      columns:[["entry","Запис"], ["date","Дата","date"], ["text","Зміст"],
        ["account_id","Рахунок",{lookup:"accounts"}], ["debit","Дебет","money"],
        ["credit","Кредит","money"], ["status","Стан",status]],
      create:{
        title:"Чернетка проводки", permission:[create,"accounts.read"], path:journal,
        fields:[
          {name:"entry_date", label:"Дата операції", type:"date", required:true},
          {name:"description", label:"Зміст операції", maxLength:500, required:true},
          postable("debit","Рахунок дебету"), postable("credit","Рахунок кредиту"),
          {name:"amount", label:"Сума, грн", type:"decimal", required:true, min:"0.01", step:"0.01"},
        ],
        body:({entry_date,description,debit,credit,amount}) => {
          if (debit === credit) throw new Error("Оберіть різні рахунки дебету й кредиту.");
          if (!cents(amount)) throw new Error("Сума проводки має бути більшою за нуль.");
          return {entry_date, description, lines:[{account_id:debit, debit:amount}, {account_id:credit, credit:amount}]};
        },
      },
    },
    {
      key:"accounts", title:"План рахунків", permission:"accounts.read", path:company+"accounts/",
      columns:[["code","Код"],["name","Назва"],
        ["account_type","Тип",{asset:"Актив", liability:"Зобов’язання", equity:"Власний капітал",
          income:"Дохід", expense:"Витрати", off_balance:"Позабалансовий"}],
        ["normal_balance","Сальдо",{debit:"Дебетове", credit:"Кредитове", debit_credit:"Дебетове й кредитове"}],
        ["is_postable","Для проводок","boolean"],["is_active","Активний","boolean"]],
    },
    {
      key:"periods", title:"Періоди", permission:"accounting.periods.read", path:accountingPeriods,
      columns:[["start_date","Початок","date"], ["end_date","Кінець","date"],
        ["status","Стан",{open:"Відкрито", closed:"Закрито"}], ["closed_at","Закрито","datetime"]],
      create:{title:"Новий період", permission:"accounting.periods.manage", path:accountingPeriods,
        fields:[{...month, min:"2000-01", max:"2100-12"}], body:periodBody},
    },
    {
      key:"tax", title:"Податок на прибуток", permission:read, path:company+"profit-tax/status",
      rows:data => data.drafts,
      columns:[["id","Чернетка"], ["period_end","Кінець періоду","date"], ["revision","Версія"], created],
      links:[["Розрахувати податок","/api/v1/profit-tax/panel",read]],
    },
  ],
};

const vat = {
  key:"vat", title:"ПДВ", group:"Облік", icon:"vat", views:[
    {
      key:"invoices", title:"Податкові накладні", permission:read, path:company+"tax-invoices",
      hint:"По 100 записів у порядку додавання. Для наступної сторінки введіть останній номер запису.",
      filters:[{name:"after_id", label:"Після запису №", type:"integer", min:0}],
      columns:[["id","Запис"], ["document_number","Номер ПН"], ["document_date","Дата","date"],
        ["direction","Напрям",direction], ["seller_name","Постачальник"], ["buyer_name","Покупець"]],
    },
    {
      key:"register", title:"Реєстр ПН і РК", permission:read,
      hint:"Стан реєстрації на момент запиту. Оберіть період до 367 днів.",
      filters:[...span,{name:"direction", label:"Напрям", type:"select", options:Object.entries(direction)}],
      path:({date_from,date_to,direction}, ctx) => {
        const query = new URLSearchParams({date_from,date_to,as_of:new Date().toISOString()});
        if (direction) query.set("direction",direction);
        return "/companies/"+ctx.company_id+"/vat-registers?"+query;
      },
      rows:data => data.register,
      columns:[["document_date","Дата","date"], ["document_type","Тип",{PN:"ПН",RK:"РК"}],
        ["document_number","Номер"], ["direction","Напрям",direction],
        ["taxable_base","База","money"], ["tax_amount","ПДВ","money"],
        ["registration_status","Реєстрація",{prepared:"Підготовлено", submitted:"Подано",
          registered:"Зареєстровано", suspended:"Зупинено", rejected:"Відхилено", unknown:"Невідомо"}]],
    },
    {
      key:"declarations", title:"Декларації", permission:read, path:company+"vat-declarations",
      hint:"До 100 версій, спочатку найновіші. Для наступної сторінки пропустіть 100, 200 або більше записів.",
      filters:[{name:"offset", label:"Пропустити записів", type:"integer", min:0}],
      columns:[["period_start","Початок","date"], ["snapshot_version","Версія"],
        ["output_vat","Зобов’язання","money"], ["input_vat_credit","Кредит","money"],
        ["vat_payable","До сплати","money"], ["closing_negative_carry","Від’ємне значення","money"],
        ["currency_code","Валюта"]],
    },
  ],
};

const payroll = {
  key:"payroll", title:"Зарплата", group:"Облік", icon:"payroll", views:[
    {
      key:"periods", title:"Періоди", permission:hr, path:periods,
      columns:[["start_date","Від","date"], ["end_date","До","date"],
        ["status","Стан",{draft:"Чернетка", finalized:"Завершено"}], ["finalized_at","Завершено","datetime"]],
      create:{title:"Новий період", permission:manageHR, path:periods, fields:[month], body:payrollBody},
      links:[["Додатки Д1, Д5, Д6","/api/v1/companies/{company_id}/payroll-annexes/panel",manageHR]],
    },
    {
      key:"register", title:"Відомість", permission:hr,
      hint:"Поточні розрахунки за договорами без початкових боргів. За наявності зауважень перевірте нарахування й виплати.",
      filters:[{name:"period", label:"Період", type:"select", lookup:"payrollPeriods", required:true}],
      path:({period}, ctx) => "/companies/"+ctx.company_id+"/payroll-periods/"+period+"/register",
      rows:data => data.rows,
      columns:[["employee_id","Працівник",{lookup:"employees"}],["employment_contract_id","Договір №"],
        ["currency_code","Валюта"], ["gross_amount","Нараховано","money"], ["net_amount","Після податків","money"],
        ["paid_amount","Виплачено без авансу","money"], ["available_to_pay","Доступно","money"],
        [r => r.issues.map(i => payrollIssues[i] || "Потрібна перевірка").join(", ") || status[r.accrual_status],
          "Перевірка"]],
    },
    {
      key:"employees", title:"Працівники", permission:hr, path:employees,
      columns:[["employee_number","Табельний №"], [fullname,"Працівник"], ["hire_date","Прийняття","date"],
        ["termination_date","Звільнення","date"], ["status","Стан",{active:"Працює", inactive:"Неактивний", terminated:"Звільнено"}]],
      create:{title:"Новий працівник", permission:manageHR, path:employees, fields:[
        {name:"employee_number", label:"Табельний номер", required:true, maxLength:100},
        {name:"last_name", label:"Прізвище", required:true, maxLength:100},
        {name:"first_name", label:"Ім’я", required:true, maxLength:100},
        {name:"middle_name", label:"По батькові", maxLength:100},
        {name:"hire_date", label:"Дата прийняття", type:"date", required:true},
      ]},
      links:[["Реквізити й документи","/api/v1/payroll-setup/panel",hr]],
    },
  ],
};

function assetDirectory(key,title,suffix,add,responsible=false) {
  const path = assets+suffix;
  const fields = responsible ? [{name:"display_name", label:"ПІБ", required:true, maxLength:255}] : [
    {name:"code", label:"Код", required:true, maxLength:100},
    {name:"name", label:"Назва", required:true, maxLength:255},
  ];
  return {
    key, title, path, permission:read,
    columns:[...fields.map(f => [f.name,f.label]), ["is_active","Активна картка","boolean"], created],
    create:{title:add, permission:create, path, fields},
  };
}

const fixedAssets = {
  key:"assets", title:"Основні засоби", group:"Облік", icon:"assets", views:[
    {
      key:"cards", title:"Картки", path:assets, permission:read,
      columns:[["asset_number","Інвентарний №"], ["name","Назва"], ["acquisition_date","Придбано","date"],
        ["original_cost","Первісна вартість","money"], ["useful_life_months","Строк, міс."],
        ["depreciation_method","Амортизація",depreciation],
        ["status","Стан",{draft:"Чернетка", ready_for_commissioning:"Готовий до введення",
          in_service:"В експлуатації", suspended:"Призупинено", disposed:"Вибув"}]],
      create:{
        title:"Чернетка картки", permission:[create,"accounts.read"], path:assets,
        fields:[
          {name:"asset_number", label:"Інвентарний номер", required:true, maxLength:100},
          {name:"name", label:"Назва об’єкта", required:true, maxLength:255},
          {name:"asset_group_id", label:"Група", type:"select", lookup:"assetGroups", required:true},
          {name:"acquisition_date", label:"Дата придбання", type:"date", required:true},
          {name:"original_cost", label:"Первісна вартість, грн", type:"decimal", min:0, step:"0.01", required:true},
          {name:"salvage_value", label:"Ліквідаційна вартість, грн", type:"decimal", min:0, step:"0.01", required:true},
          {name:"useful_life_months", label:"Строк використання, міс.", type:"integer", min:1, required:true},
          {name:"depreciation_method", label:"Метод амортизації", type:"select", options:Object.entries(depreciation), required:true},
          {name:"expected_output", label:"Очікуваний випуск", type:"decimal", min:"0.000001", step:"0.000001",
            hint:"Для виробничого методу"},
          postable("asset_account_id","Рахунок активу"),
          postable("accumulated_depreciation_account_id","Рахунок зносу"),
          postable("depreciation_expense_account_id","Рахунок витрат"),
          {name:"location_id", label:"Місце експлуатації", type:"select", lookup:"locations"},
          {name:"responsible_person_id", label:"Відповідальна особа", type:"select", lookup:"responsiblePersons"},
        ],
        body:values => {
          if (cents(values.salvage_value) > cents(values.original_cost)) {
            throw new Error("Ліквідаційна вартість перевищує первісну.");
          }
          if (values.depreciation_method === "production" && !values.expected_output) {
            throw new Error("Для виробничого методу вкажіть очікуваний випуск.");
          }
          return values;
        },
      },
    },
    assetDirectory("groups","Групи","/groups","Нова група"),
    assetDirectory("locations","Місця","/locations","Нове місце експлуатації"),
    assetDirectory("responsible","Відповідальні","/responsible-persons","Нова відповідальна особа",true),
    {
      key:"movement", title:"Рух", path:company+"fixed-asset-reports/movement", permission:read, filters:span,
      rows:data => data.lines.map(line => ({...line, reconciled:data.reconciled})),
      columns:[["asset_number","Інвентарний №"], ["current_name","Назва"], ["opening_net","На початок","money"],
        ["closing_cost","Вартість на кінець","money"], ["closing_accumulated","Знос на кінець","money"],
        ["closing_net","Залишкова вартість","money"], ["reconciled","Звіт звірено","boolean"]],
    },
  ],
};

const budget = {
  key:"budget", title:"Бюджети", group:"Аналітика", icon:"budget", views:[
    {
      key:"plans", title:"Бюджетні плани", path:company+"budget/status", permission:reports, rows:data => data.plans,
      columns:[["year","Рік"],["scenario","Сценарій"],["revision","Версія"],["reason","Підстава"],created],
      links:[["Планування й аналіз","/api/v1/budget/panel",reports]],
    },
    {
      key:"management", title:"Управлінський облік", path:company+"management/status",
      permission:reports, rows:data => data.reports,
      columns:[["start","Від","date"],["end","До","date"],["revision","Версія"],
        ["include_departments","За підрозділами","boolean"],created],
      links:[["Доходи й витрати","/api/v1/management/panel",reports]],
    },
  ],
};

const analytics = {
  key:"reports", title:"Звіти", group:"Аналітика", icon:"reports", views:[
    {
      key:"catalog", title:"Доступні звіти", permission:reports, path:company+"reports/catalog", rows:data => data.reports,
      columns:[["title","Звіт"],["description","Опис"]],
      links:[["Формування й експорт","/api/v1/reports/panel",reports]],
    },
    {
      key:"trial", title:"Оборотно-сальдова відомість", permission:read, path:company+"trial-balance",
      filters:span, rows:data => data.lines,
      columns:[["account_code","Код"],["account_name","Рахунок"],["opening_debit","Дт на початок","money"],
        ["opening_credit","Кт на початок","money"],["period_debit","Оборот Дт","money"],
        ["period_credit","Оборот Кт","money"],["closing_debit","Дт на кінець","money"],
        ["closing_credit","Кт на кінець","money"]],
    },
  ],
};

export const finance = [ledger, vat, payroll, fixedAssets, budget, analytics];

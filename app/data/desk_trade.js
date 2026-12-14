// Lists and draft creation use the company routes. Never confirm, post or send on save.
const path = name => "/companies/{company_id}/" + name;
const route = (name, permission) => ({path:path(name), permission});
const active = data => data.filter(row => row.is_active);
const person = row => [row.name, row.edrpou || "№" + row.id].join(" · ");
const productName = row => [row.name, row.sku].join(" · ");
const units = {pcs:"шт", kg:"кг", g:"г", l:"л", ml:"мл", m:"м", cm:"см"};
const types = {customer:"Покупець", supplier:"Постачальник", both:"Покупець і постачальник"};
const vatStatus = {unknown:"Не визначено", vat_payer:"Платник ПДВ", non_vat_payer:"Неплатник ПДВ"};
const currencies = {UAH:"UAH · Гривня", EUR:"EUR · Євро", USD:"USD · Долар США"};
const kinds = {order:"Замовлення", invoice:"Рахунок"};
const status = {
  draft:"Чернетка", confirmed:"Підтверджено", partially_fulfilled:"Частково виконано",
  fulfilled:"Виконано", cancelled:"Скасовано", posted:"Проведено", reversed:"Сторновано",
};
const warehouseTypes = {receipt:"Надходження", issue:"Вибуття", adjustment:"Коригування"};
const directions = {incoming:"Надходження", outgoing:"Виплата"};
const rates = {
  VAT20:"20 %", VAT7:"7 %", VAT14:"14 %", VAT0:"0 %",
  VAT_EXEMPT:"Звільнено від ПДВ", VAT_OUT_OF_SCOPE:"Поза об’єктом ПДВ", non_vat_payer:"Продавець не є платником ПДВ",
};
const recognition = {first_event:"Перша подія", cash_method:"Касовий метод", manual:"Вручну"};
const priceModes = {inclusive:"Ціна з ПДВ", exclusive:"Ціна без ПДВ"};
const partyList = route("counterparties", "counterparties.read");
const productList = route("products", "products.read");
const warehouseList = route("warehouses", "warehouse.read");
const accountList = route("accounts/", "accounts.read");
const bankList = route("bank-accounts", "bank_accounts.read");
const deskList = route("cash-desks", "cash_desks.read");
const contractList = route("contracts", "contracts.read");

export const tradeLookups = {
  counterparties: {...partyList, label:person, rows:active},
  suppliers: {...partyList, label:person, rows:data=>active(data).filter(r=>["both","supplier"].includes(r.counterparty_type))},
  products: {...productList, label:productName, rows:active},
  warehouses: {...warehouseList, rows:active},
  contracts: {...contractList, rows:data=>data.filter(r=>r.status==="active"),
    label:r=>[r.number, r.name, r.currency_code].filter(Boolean).join(" · ")},
  postableAccounts: {...accountList, rows:data=>active(data).filter(r=>r.is_postable), label:r=>r.code+" · "+r.name},
  bankAccounts: {...bankList, rows:active, label:r=>[r.name,r.account_number,r.currency_code].join(" · ")},
  cashDesks: {...deskList, rows:active, label:r=>[r.code,r.name,r.currency_code].join(" · ")},
  // Historical documents can refer to inactive entries. Preserve names without making them selectable on new drafts.
  partyHistory: {...partyList, label:person},
  productHistory: {...productList, label:productName},
  warehouseHistory: warehouseList,
  bankHistory: {...bankList, label:r=>r.name+" · "+r.account_number},
  cashHistory: {...deskList, label:r=>r.code+" · "+r.name},
  accountHistory: {...accountList, label:r=>r.code+" · "+r.name},
};

const choice = (name,label,map,extra={}) => ({name,label,type:"select",required:true,options:Object.entries(map),...extra});
const ref = (name,label,lookup,required=true) => ({name,label,lookup,required});
const date = (name,label) => ({name,label,type:"date",required:true,value:"today"});
const nameField = {name:"name",label:"Назва",required:true,maxLength:255};
const numberField = {name:"number",label:"Номер",required:true,maxLength:100};
const currency = choice("currency_code","Валюта",currencies,{value:"UAH"});
const terms = {name:"payment_term_days",label:"Строк оплати, днів",type:"integer",min:0,max:2147483647};
const credit = {name:"credit_limit",label:"Кредитний ліміт",type:"decimal",min:0,step:"0.01"};
const partyField = ref("counterparty_id","Контрагент","counterparties");
const contract = ref("contract_id","Договір","contracts",false);
const partyColumn = ["counterparty_id","Контрагент",{lookup:"partyHistory"}];
const currencyColumn = ["currency_code","Валюта"];
const activeColumn = ["is_active","Активність",{true:"Активно",false:"Неактивно"}];
const statusColumn = ["status","Стан",status];
const docColumns = [["number","Номер"],["document_date","Дата","date"]];
const goodsColumns = [["product_id","Товар",{lookup:"productHistory"}],["warehouse_id","Склад",{lookup:"warehouseHistory"}],
  ["quantity","Кількість","number"]];
const directory = {
  key:"catalog", title:"Довідники", icon:"book", group:"Довідники",
  views:[
    {
      key:"counterparties", title:"Контрагенти", ...partyList,
      columns:[["name","Назва"],["edrpou","ЄДРПОУ"],["counterparty_type","Вид",types],
        ["vat_status","Статус ПДВ",vatStatus],["default_currency_code","Валюта"],activeColumn],
      create:{title:"Новий контрагент",...route("counterparties","counterparties.create"),fields:[
        nameField, {name:"short_name",label:"Скорочена назва",maxLength:255},
        choice("counterparty_type","Вид контрагента",types,{value:"both"}),
        {name:"edrpou",label:"Код ЄДРПОУ",pattern:"[0-9]{8}",maxLength:8,hint:"8 цифр"},
        {name:"tax_number",label:"Податковий номер",pattern:"[0-9]{1,20}",maxLength:20},
        choice("vat_status","Статус ПДВ",vatStatus,{value:"unknown"}),
        {name:"vat_number",label:"ІПН платника ПДВ",pattern:"[0-9]{1,20}",maxLength:20},
        {...currency,name:"default_currency_code"},terms,credit,
      ]},
    },
    {
      key:"products", title:"Номенклатура", ...productList,
      columns:[["name","Товар"],["sku","Артикул"],["base_uom_code","Одиниця",units],activeColumn],
      create:{title:"Новий товар",...route("products","products.create"),fields:[
        nameField,{name:"sku",label:"Артикул",required:true,maxLength:100},
        choice("base_uom_code","Одиниця виміру",units),
      ]},
    },
    {
      key:"contracts", title:"Договори", ...contractList,
      columns:[["number","Номер"],["name","Назва"],partyColumn,["start_date","Початок","date"],
        ["end_date","Закінчення","date"],currencyColumn,["status","Стан",{draft:"Чернетка",active:"Чинний",closed:"Закрито"}]],
      create:{title:"Чернетка договору",...route("contracts",["contracts.create","counterparties.read"]),fields:[
        numberField,{...nameField,required:false},partyField,
        choice("contract_type","Вид договору",{sales:"Продаж",purchase:"Закупівля",mixed:"Змішаний"}),
        date("start_date","Початок дії"),{name:"end_date",label:"Кінець дії",type:"date"},currency,terms,credit,
      ],body:values=>{
        if (values.end_date && values.end_date < values.start_date) throw new Error("Кінець дії передує початку договору.");
        return values;
      }},
    },
  ],
};

const goods = [
  ref("product_id","Товар","products"),ref("warehouse_id","Склад","warehouses"),
  {name:"quantity",label:"Кількість",type:"decimal",min:"0.0001",step:"0.0001",required:true},
];
const unitPrice = {name:"unit_price",label:"Ціна за одиницю",type:"decimal",min:0,step:"0.0001",required:true};
const lineFields = {name:"lines",type:"lines",label:"Позиції",required:true,fields:[
  ...goods,unitPrice,
  choice("tax_rate_code","Ставка або категорія ПДВ",rates),
  choice("tax_recognition_method","Метод визнання",recognition,{required:false}),
  choice("tax_price_mode","Вид ціни",priceModes,{required:false}),
  {name:"tax_legal_basis",label:"Підстава для ПДВ",maxLength:500,
    hint:"Для спеціальних ставок, пільг, касового методу та неплатника вкажіть підставу."},
]};

// Keep decimal strings intact down to 1/10000. No client-side calculation or rounding of tax.
function validateGoods(line, index, price, adjustment=false) {
  const format = /^\d{1,14}(?:\.\d{1,4})?$/;
  const quantity = String(line.quantity);
  const magnitude = adjustment ? quantity.replace(/^-/,"") : quantity;
  if (!format.test(magnitude) || !/[1-9]/.test(magnitude) || !format.test(line[price])) {
    throw new Error("Позиція "+(index+1)+". Перевірте кількість і ціну. Допустимо до 14 цифр у цілій частині та 4 після коми.");
  }
}

function tradeLine(line,index) {
  validateGoods(line,index,"unit_price");
  const {tax_rate_code:code,tax_recognition_method:method,tax_price_mode:mode,tax_legal_basis:basis,...goods} = line;
  const prefix = "Позиція "+(index+1)+". ";
  if (!Object.hasOwn(rates,code)) throw new Error(prefix+"Виберіть категорію ПДВ.");
  if ((code !== "VAT20" || method === "cash_method") && !basis?.trim()) {
    throw new Error(prefix+"Вкажіть підставу для вибраної умови ПДВ.");
  }
  if (code === "non_vat_payer") {
    if (method || mode) throw new Error(prefix+"Для неплатника залиште метод і вид ціни порожніми.");
    return {...goods,no_vat_reason:code,tax_legal_basis:basis};
  }
  if (!mode || !method) throw new Error(prefix+"Виберіть метод визнання та вид ціни.");
  const manual = ["VAT_EXEMPT","VAT_OUT_OF_SCOPE"].includes(code);
  if (manual !== (method === "manual")) {
    throw new Error(prefix+"Ручне визнання застосовується до звільнених операцій та операцій поза об’єктом ПДВ.");
  }
  return line;
}

function commercial(direction,kind) {
  const order = kind === "order", buy = direction === "purchase";
  return {
    key:order?"orders":"invoices", title:order?"Замовлення":"Рахунки",
    ...route("trade-documents","trade_documents.read"),
    rows:data=>data.filter(r=>r.direction===direction && r.kind===kind),
    columns:[...docColumns,partyColumn,[r=>r.lines.length,"Позицій","number"],currencyColumn,statusColumn],
    create:{
      title:order?"Нове замовлення":"Новий рахунок",
      hint:"Збережеться чернетка. Для платника ПДВ заповніть метод визнання та вид ціни. Для неплатника залиште ці два поля порожніми.",
      ...route("trade-documents",["trade_documents.create","counterparties.read","products.read","warehouse.read"]),
      fields:[numberField,date("document_date","Дата документа"),
        buy?ref("counterparty_id","Постачальник","suppliers"):partyField,contract,currency,
        buy?{...terms,hint:"Порожньо — з договору або картки постачальника. Нуль — одразу."}:terms,lineFields],
      body:values=>({...values,direction,kind,lines:values.lines.map(tradeLine)}),
    },
  };
}

function positions(direction) {
  return {
    key:"positions", title:"Позиції", ...(direction?route("trade-documents","trade_documents.read"):route("documents","documents.read")),
    rows:data=>data.filter(r=>!direction || r.direction===direction).flatMap(r=>r.lines.map(line=>({
      ...line, number:r.number, document_date:r.document_date, kind:r.kind, document_type:r.document_type,
      currency_code:r.currency_code, status:r.status, vat:line.tax_rate_code || line.no_vat_reason,
    }))),
    columns:[...docColumns,direction?["kind","Документ",kinds]:["document_type","Документ",warehouseTypes],
      ...goodsColumns,...(direction?[["unit_price","Ціна","number"],currencyColumn,["vat","ПДВ",rates],
        ["tax_price_mode","Вид ціни",priceModes]]:[["price","Ціна","number"]]),statusColumn],
  };
}

const stockDocuments = {
  key:"documents",title:"Документи",...route("documents","documents.read"),
  columns:[...docColumns,["document_type","Операція",warehouseTypes],[r=>r.lines.length,"Позицій","number"],statusColumn],
  create:{
    title:"Новий документ",hint:"Збережеться чернетка. Залишки змінюються після проведення.",...route("documents",["documents.create","warehouse.read","products.read"]),
    fields:[{...numberField,maxLength:50},date("document_date","Дата документа"),
      choice("document_type","Операція",warehouseTypes),
      {...lineFields,fields:[goods[0],goods[1],
        {name:"quantity",label:"Кількість",type:"decimal",step:"0.0001",required:true,
          hint:"Для надходження й вибуття введіть додатне число. Для коригування вкажіть різницю зі знаком."},
        {...unitPrice,name:"price"}]},
    ],
    body:values=>{
      values.lines.forEach((line,i)=>validateGoods(line,i,"price",values.document_type==="adjustment"));
      return values;
    },
  },
};
const warehouse = {
  key:"warehouses",title:"Склади",...warehouseList,columns:[["name","Назва складу"],activeColumn],
  create:{title:"Новий склад",...route("warehouses","warehouse.create"),fields:[nameField]},
};
const reportRights = ["reports.read","journal_entries.read"];
function stockReport(kind) {
  const overview = kind === "stock";
  const item = [["product","Номенклатура"],["warehouse","Склад"],["unit","Од.",units]];
  return {
    key:overview?"balances":"movements",title:overview?"Залишки":"Рух запасів",
    ...route("reports/query",[...reportRights,"products.read","warehouse.read","documents.read","trade_documents.read"]),
    method:"POST",body:values=>({...values,kind}),rows:result=>result.rows.map(row=>row.values),
    hint:"Виберіть період до 366 календарних днів включно.",
    filters:[date("start","Від"),date("end","До"),
      ref("warehouse_id","Склад","warehouseHistory",false),ref("product_id","Товар","productHistory",false)],
    columns:overview?[...item,["opening","На початок","number"],["received","Прихід","number"],
      ["issued","Видаток","number"],["closing","На кінець","number"],["value","Вартість, грн","money"]]:
      [["date","Дата","date"],["document","Документ"],["operation","Операція"],...item,
        ["quantity","Зміна кількості","number"],["value","Зміна вартості, грн","money"]],
  };
}

function payments(cash) {
  const source = cash?"cash_desk_id":"bank_account_id";
  const label = cash?"Каса":"Рахунок";
  return {
    key:"payments",title:"Платежі",...route("payments","payments.read"),
    rows:data=>data.filter(r=>r[source]!=null),
    columns:[["number","Номер"],["payment_date","Дата","date"],[source,label,{lookup:cash?"cashHistory":"bankHistory"}],
      partyColumn,["direction","Напрям",directions],["amount","Сума","money"],currencyColumn,statusColumn],
    create:{
      title:"Новий платіж",
      ...route("payments",["payments.manage","counterparties.read",cash?"cash_desks.read":"bank_accounts.read"]),
      fields:[numberField,date("payment_date","Дата платежу"),choice("direction","Напрям",directions),
        ref(source,label,cash?"cashDesks":"bankAccounts"),partyField,contract,currency,
        {name:"amount",label:"Сума",type:"decimal",step:"0.01",min:"0.01",required:true,hint:"Буде збережено чернетку платежу."},
        {name:"description",label:"Призначення платежу",type:"textarea",maxLength:500}],
      body:values=>{
        if (!/^\d{1,16}(?:\.\d{1,2})?$/.test(values.amount) || !/[1-9]/.test(values.amount)) {
          throw new Error("Сума має бути додатною. Введіть до 16 цифр у цілій частині та до 2 після коми.");
        }
        return values;
      },
    },
  };
}

function paymentSources(cash) {
  const code = cash?"code":"account_number";
  const label = cash?"Код каси":"Номер рахунку";
  return {
    key:cash?"desks":"accounts",title:cash?"Каси":"Рахунки",...(cash?deskList:bankList),
    columns:[["name","Назва"],[code,label],currencyColumn,
      ["accounting_account_id","Рахунок обліку",{lookup:"accountHistory"}],activeColumn],
    create:{
      title:cash?"Нова каса":"Новий рахунок",
      ...route(cash?"cash-desks":"bank-accounts",[cash?"cash_desks.manage":"bank_accounts.manage","accounts.read"]),
      fields:[nameField,{name:code,label,required:true,maxLength:100},currency,
        ref("accounting_account_id","Рахунок обліку","postableAccounts")],
    },
  };
}

// Older drafts may have neither payment reference. Never infer a bank, a cash desk or a transfer.
const unassigned = {
  key:"unassigned",title:"Без джерела",hint:"Тут зібрано платежі без прив’язки до каси або банківського рахунку.",...route("payments","payments.read"),
  rows:data=>data.filter(r=>r.bank_account_id==null && r.cash_desk_id==null),
  columns:[["number","Номер"],["payment_date","Дата","date"],partyColumn,
    ["direction","Напрям",directions],["amount","Сума","money"],currencyColumn,statusColumn],
};

const statements = {
  key:"statements",title:"Останні файли виписок",
  hint:"Тут показано виписки зі 100 останніх доступних файлів журналу обміну.",
  ...route("exchange/status",[...reportRights,"bank_accounts.read","payments.read"]),
  rows:data=>data.files.filter(r=>r.kind==="bank_statement"),
  columns:[["filename","Файл"],["created_at","Час обміну","datetime"],
    ["flow","Напрям",{import:"Імпорт",export:"Експорт"}],["target_id","№ виписки"],["verified","Підпис перевірено","boolean"]],
  links:[["Журнал обміну","/api/v1/exchange/panel","reports.read"]],
};

export const trade = [
  directory,
  {key:"sales",title:"Продажі",icon:"sales",group:"Операції",
    views:[commercial("sale","order"),commercial("sale","invoice"),positions("sale")]},
  {key:"purchases",title:"Закупівлі",icon:"purchases",group:"Операції",
    views:[commercial("purchase","order"),commercial("purchase","invoice"),positions("purchase")]},
  {key:"stock",title:"Склад",icon:"stock",group:"Операції",
    views:[stockDocuments,positions(),stockReport("stock"),stockReport("movements"),warehouse]},
  {key:"cash",title:"Каса",icon:"cash",group:"Операції",views:[payments(true),paymentSources(true)]},
  {key:"bank",title:"Банк",icon:"bank",group:"Операції",views:[payments(false),paymentSources(false),unassigned,statements]},
];

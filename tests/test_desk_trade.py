"""Read the actual ES module with Node and validate draft payloads against the API schemas."""
import json
from pathlib import Path
import subprocess
from types import SimpleNamespace

import pytest

from app.schemas.bank_account import BankAccountCreate
from app.schemas.cash_desk import CashDeskCreate
from app.schemas.contract import ContractCreate
from app.schemas.counterparty import CounterpartyCreate
from app.schemas.document import DocumentCreate
from app.schemas.payment import PaymentCreateRequest
from app.schemas.product import ProductCreate
from app.schemas.reports import Report
from app.schemas.trade_document import TradeDocumentCreate
from app.schemas.warehouse import WarehouseCreate
from app.services.company_vat_policy_service import validate_line_vat_policy
from app.services.currency_catalog import SYSTEM_CURRENCIES
from app.services.uom_catalog import SYSTEM_UNITS


@pytest.fixture(scope="module")
def forms():
    script = r"""
import fs from "node:fs";
import assert from "node:assert/strict";
const {trade,tradeLookups} = await import("data:text/javascript;base64,"+fs.readFileSync(0).toString("base64"));
const views = Object.fromEntries(trade.flatMap(m=>m.views.map(v=>[m.key+"/"+v.key,v])));
const sample = {name:"Тест", edrpou:"00003335", sku:"А1", code:"К01", number:"Т-1", account_number:"UA-TEST",
  quantity:"1.0001", amount:"9007199254740993.05", unit_price:"23.4567", price:"12.3456",
  tax_recognition_method:"first_event", tax_price_mode:"exclusive", document_type:"receipt"};
const values = fields=>Object.fromEntries(fields.filter(f=>f.required || f.name in sample).map(f=>
  [f.name, f.lookup ? 7 : f.type==="date" ? "2026-03-10" :
    f.type==="lines" ? [values(f.fields),values(f.fields)] : sample[f.name] ?? f.value ?? f.options[0][0]]));
const output = {drafts:{},reports:{},tax:[],negative:[],filtered:{},lookups:{}};
for (const [k,v] of Object.entries(views)) {
  if(v.create) {
    const c = v.create, data = values(c.fields);
    assert.equal(c.path,v.path);
    assert.equal(c.method || "POST","POST");
    assert(!c.path.includes("confirm") && !c.path.includes("post"));
    output.drafts[k] = c.body ? c.body(data) : data;
  }
  if(v.method==="POST") {
    assert.equal(v.path,"/companies/{company_id}/reports/query");
    output.reports[k] = v.body(values(v.filters));
  }
}
const fixtures = [
  {id:1,is_active:true,is_postable:true,counterparty_type:"customer",status:"draft"},
  {id:2,is_active:true,is_postable:false,counterparty_type:"supplier",status:"active"},
  {id:3,is_active:false,is_postable:true,counterparty_type:"both",status:"closed"},
];
for (const [key,def] of Object.entries(tradeLookups)) {
  output.lookups[key] = (def.rows ? def.rows(fixtures) : fixtures).map(r=>r.id);
}
const docs = Object.values(output.drafts).filter(r=>r.direction && r.kind);
const payments = [output.drafts["cash/payments"],output.drafts["bank/payments"],{bank_account_id:null,cash_desk_id:null}];
for (const k of ["sales/orders","sales/invoices","purchases/orders","purchases/invoices","cash/payments","bank/payments"]) {
  const rows = views[k].rows(k.endsWith("payments")?payments:docs);
  assert.equal(rows.length,1);
  output.filtered[k] = rows[0];
}
assert.deepEqual(views["bank/unassigned"].rows(payments), [payments[2]]);
for (const key of ["bank/payments","cash/payments"]) {
  const valid = output.drafts[key];
  for (const amount of ["0.00","-0.01","12.345","10000000000000000","1e3"]) {
    assert.throws(()=>views[key].create.body({...valid,amount}), /Сума/);
  }
}
const create = views["sales/invoices"].create;
const data = values(create.fields), line = data.lines[0];
const request = x=>create.body({...data,lines:[{...line,...x}]}).lines[0];
const fields = create.fields.find(f=>f.name==="lines").fields;
for (const [code] of fields.find(f=>f.name==="tax_rate_code").options) {
  const non = code==="non_vat_payer";
  const method = ["VAT_EXEMPT","VAT_OUT_OF_SCOPE"].includes(code)?"manual":"first_event";
  output.tax.push(request({tax_rate_code:code,tax_recognition_method:non?undefined:method,
    tax_price_mode:non?undefined:"exclusive",tax_legal_basis:"Тестова підстава"}));
}
const cases = {
  tooPrecise:{unit_price:"1.12345"}, negative:{quantity:"-1"}, zero:{quantity:"0"}, overflow:{quantity:"100000000000000"},
  missingMethod:{tax_recognition_method:undefined}, missingMode:{tax_price_mode:undefined},
  manualTaxable:{tax_recognition_method:"manual"}, missingBasis:{tax_rate_code:"VAT14"},
  cashMissingBasis:{tax_recognition_method:"cash_method"},
  exemptionAutomatic:{tax_rate_code:"VAT_EXEMPT",tax_legal_basis:"Тест"},
  nonPayerWithMode:{tax_rate_code:"non_vat_payer",tax_legal_basis:"Тест"},
};
for (const [k, item] of Object.entries(cases)) {
  assert.throws(()=>request(item),/Позиція 1/);
  output.negative.push(k);
}
const stock = views["stock/documents"].create;
const issue = {...values(stock.fields),document_type:"issue"};
issue.lines[1].quantity="-1.1000";
assert.throws(()=>stock.body(issue),/Позиція 2/);
assert.equal(stock.body({...issue,document_type:"adjustment"}).lines[1].quantity,"-1.1000");
const contract = views["catalog/contracts"].create;
assert.throws(()=>contract.body({...values(contract.fields),end_date:"2026-03-09"}),/Кінець дії/);
const options = (key,field)=>views[key].create.fields.find(f=>f.name===field).options.map(r=>r[0]);
output.uom = options("catalog/products","base_uom_code");
output.currency = options("bank/payments","currency_code");
console.log(JSON.stringify(output));
"""
    module = Path(__file__).resolve().parents[1] / "app" / "data" / "desk_trade.js"
    run = subprocess.run(["node", "--input-type=module", "-e", script], input=module.read_bytes(),
                         stdout=subprocess.PIPE, timeout=15, check=True)
    return json.loads(run.stdout)


@pytest.mark.parametrize(("view", "model"), [
    ("catalog/counterparties", CounterpartyCreate), ("catalog/products", ProductCreate),
    ("catalog/contracts", ContractCreate), ("stock/warehouses", WarehouseCreate),
    ("stock/documents", DocumentCreate), ("bank/accounts", BankAccountCreate),
    ("cash/desks", CashDeskCreate), ("sales/orders", TradeDocumentCreate),
    ("sales/invoices", TradeDocumentCreate), ("purchases/orders", TradeDocumentCreate),
    ("purchases/invoices", TradeDocumentCreate), ("bank/payments", PaymentCreateRequest),
    ("cash/payments", PaymentCreateRequest),
])
def test_draft(forms, view, model):
    body = forms["drafts"][view]
    assert set(body) <= model.model_fields.keys()
    obj = model.model_validate(body)
    assert not set(body) & {"company_id", "created_by", "status"}
    if view in forms["filtered"]:
        assert forms["filtered"][view] == body
    if isinstance(obj, TradeDocumentCreate):
        assert obj.direction == ("sale" if view.startswith("sales/") else "purchase")
        assert obj.kind == ("order" if view.endswith("orders") else "invoice")
        assert len(obj.lines) == 2 and str(obj.lines[1].unit_price) == "23.4567"
        assert "payment_term_days" not in body
    if isinstance(obj, PaymentCreateRequest):
        assert body["amount"] == "9007199254740993.05" == str(obj.amount)
        assert bool(obj.bank_account_id) == view.startswith("bank/")
        assert bool(obj.cash_desk_id) == view.startswith("cash/")


def test_stock_filters(forms):
    assert set(forms["reports"]) == {"stock/balances", "stock/movements"}
    for view, body in forms["reports"].items():
        report = Report.model_validate(body)
        assert report.kind == ("stock" if view.endswith("balances") else "movements")


def test_catalogs_and_inactive_history(forms):
    assert set(forms["uom"]) == {r.code for r in SYSTEM_UNITS}
    assert set(forms["currency"]) == {r.code for r in SYSTEM_CURRENCIES}
    choices = forms["lookups"]
    for key in ["counterparties", "products", "warehouses", "cashDesks", "bankAccounts"]:
        assert choices[key] == [1, 2]
    for key in ["partyHistory", "productHistory", "warehouseHistory", "cashHistory", "bankHistory"]:
        assert choices[key] == [1, 2, 3]
    assert choices["postableAccounts"] == [1]
    assert choices["suppliers"] == choices["contracts"] == [2]


def test_category_mapping_matches_strict_policy(forms):
    assert len(forms["negative"]) == 11
    doc = TradeDocumentCreate.model_validate(dict(forms["drafts"]["sales/invoices"], lines=forms["tax"]))
    assert {row.tax_rate_code or row.no_vat_reason for row in doc.lines} == {
        "VAT20", "VAT7", "VAT14", "VAT0", "VAT_EXEMPT", "VAT_OUT_OF_SCOPE", "non_vat_payer",
    }
    for line in doc.lines:
        seller = SimpleNamespace(payer_status=line.no_vat_reason or "vat_payer", allow_cash_method=False)
        validate_line_vat_policy(policy=seller, line=line)

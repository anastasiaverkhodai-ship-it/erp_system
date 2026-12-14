"""Run financial desk mappers offline with Node and validate the resulting ERP inputs."""
from datetime import datetime
import json
from pathlib import Path
import subprocess
from urllib.parse import parse_qs, urlsplit

import pytest

from app.schemas.accounting_period import AccountingPeriodCreate
from app.schemas.employee import EmployeeCreate
from app.schemas.fixed_asset import (FixedAssetCreate, FixedAssetGroupCreate, FixedAssetLocationCreate,
                                    FixedAssetResponsiblePersonCreate)
from app.schemas.journal_entry import JournalEntryCreate
from app.schemas.payroll import PayrollPeriodCreate

MID = 481
EXAMPLES = {
    "ledger/journal": (JournalEntryCreate, dict(entry_date="2026-01-02", description="Тест",
                                              debit=7, credit=9, amount="9999999999999999.99")),
    "ledger/periods": (AccountingPeriodCreate, dict(period="2026-12")),
    "payroll/periods": (PayrollPeriodCreate, dict(period="2028-02")),
    "payroll/employees": (EmployeeCreate, dict(employee_number="T-22", first_name="Тест",
                                             last_name="Приклад", hire_date="2026-12-01")),
    "assets/groups": (FixedAssetGroupCreate, dict(code="A", name="Верстати")),
    "assets/locations": (FixedAssetLocationCreate, dict(code="B", name="Цех")),
    "assets/responsible": (FixedAssetResponsiblePersonCreate, dict(display_name="Працівник")),
    "assets/cards": (FixedAssetCreate, dict(asset_number="C", name="Верстат", asset_group_id=2,
                                          acquisition_date="2026-12-02", original_cost="4000.21",
                                          salvage_value="430.11", useful_life_months=48, asset_account_id=3,
                                          accumulated_depreciation_account_id=5, depreciation_expense_account_id=8,
                                          depreciation_method="production", expected_output="480.000001")),
}


@pytest.fixture(scope="module")
def result():
    source = (Path(__file__).resolve().parents[1] / "app/data/desk_finance.js").read_text(encoding="utf-8")
    runner = """
import assert from "node:assert/strict";
import fs from "node:fs";
const {examples,ctx,source} = JSON.parse(fs.readFileSync(0,"utf8"));
const {finance} = await import("data:text/javascript;base64,"+Buffer.from(source).toString("base64"));
const screens = Object.fromEntries(finance.flatMap(m => m.views.map(v => [m.key+"/"+v.key,v])));
const inputs = {};
for (const [k,v] of Object.entries(screens)) {
  if (!v.create) continue;
  const sample = examples[k];
  assert(sample);
  for (const f of v.create.fields) if (f.required) assert(f.name in sample, f.name);
  for (const key in sample) assert(v.create.fields.some(f => f.name === key), key);
  inputs[k] = v.create.body ? v.create.body(sample,ctx) : sample;
}
const rejects = (key,patch) => {
  try { screens[key].create.body({...examples[key],...patch},ctx); }
  catch(e) { if (/[а-яіїє]/i.test(e.message)) return true; }
  return false;
};
const invalid = {
  identical:rejects("ledger/journal",{credit:7}),
  zero:rejects("ledger/journal",{amount:"0.00"}),
  rounded:rejects("ledger/journal",{amount:"400.001"}),
  exponent:rejects("ledger/journal",{amount:"1e2"}),
  malformed:rejects("payroll/periods",{period:"2027-13"}),
  excess:rejects("assets/cards",{original_cost:"9999999999999999.91",salvage_value:"9999999999999999.92"}),
  noProductionPlan:rejects("assets/cards",{expected_output:undefined}),
};
const payroll = screens["payroll/periods"].create.body;
const journalRows = screens["ledger/journal"].rows([{id:88, ...inputs["ledger/journal"], status:"draft"}]);
const vatQuery = screens["vat/register"].path({date_from:"2026-11-01",date_to:"2026-11-30",direction:"output"},ctx);
const register = screens["payroll/register"].path({period:27},ctx);
const issue = screens["payroll/register"].columns.at(-1)[0]({issues:["accrual_not_posted"]});
const urls = Object.fromEntries(Object.entries(screens).map(([k,v]) => [k,{
  get:typeof v.path === "string" ? v.path : (k === "payroll/register" ? register : vatQuery),
  post:v.create?.path,
}]));
console.log(JSON.stringify({urls,inputs,invalid,journalRows,vatQuery,register,issue,
  ordinary:payroll({period:"2026-02"}), december:payroll({period:"2026-12"})}));
"""
    data = {"examples": {k: v for k, (_, v) in EXAMPLES.items()}, "ctx": {"company_id": MID}, "source": source}
    output = subprocess.run(["node", "--input-type=module", "-e", runner],
                            input=json.dumps(data), text=True, capture_output=True, timeout=10)
    assert output.returncode == 0, output.stderr
    return json.loads(output.stdout)


@pytest.mark.parametrize("view", EXAMPLES)
def test_create_payload_matches_erp(result, view):
    model, _ = EXAMPLES[view]
    body = result["inputs"][view]
    assert set(body) <= model.model_fields.keys()
    model.model_validate(body)
    assert not ({"company_id", "status", "created_by", "is_active"} & body.keys())


def test_journal_preserves_minor_units_and_distinct_accounts(result):
    debit, credit = result["journalRows"]
    assert debit["debit"] == credit["credit"] == "9999999999999999.99"
    assert (debit["account_id"], credit["account_id"]) == (7, 9)
    assert debit["status"] == credit["status"] == "draft"


def test_invalid_amounts_and_dates_cannot_be_submitted(result):
    assert all(result["invalid"].values()), result["invalid"]


def test_payroll_dates_cover_complete_calendar_months(result):
    assert result["inputs"]["payroll/periods"]["end_date"] == "2028-02-29"
    assert result["ordinary"]["end_date"] == "2026-02-28"
    assert result["december"]["end_date"] == "2026-12-31"


def test_payroll_company_scope_and_missing_posting(result):
    assert result["register"] == f"/companies/{MID}/payroll-periods/27/register"
    assert result["issue"] == "Нарахування не проведено"


def test_vat_cutoff_and_company_scope(result):
    url = urlsplit(result["vatQuery"])
    assert url.path == f"/companies/{MID}/vat-registers"
    args = parse_qs(url.query)
    assert datetime.fromisoformat(args.pop("as_of")[0]).tzinfo
    assert args == {"date_from": ["2026-11-01"], "date_to": ["2026-11-30"], "direction": ["output"]}

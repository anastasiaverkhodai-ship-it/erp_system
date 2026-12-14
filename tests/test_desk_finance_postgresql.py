"""Financial desk screens against live ERP routes on a fresh socket-only PostgreSQL."""
from copy import deepcopy
from datetime import datetime, timezone
from decimal import Decimal
import os
from urllib.parse import parse_qsl, urlencode, urlsplit

import pytest
import pytest_asyncio
from sqlalchemy import select, text
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import create_async_engine
from sqlalchemy.pool import NullPool

from app.api.v1 import fixed_asset_reports
from app.models.fixed_asset import FixedAsset
from app.models.hr_change import HRChange
from app.models.journal_entry import JournalEntry
from app.services.vat_register_service import TABLES
from desk_fixtures import (_profit_runtime, _management_runtime, _treasury_runtime, _fx_runtime,
                           _reports_runtime, _control_runtime, _exchange_runtime, _desk_runtime, desk_db)
from test_desk_finance import MID, result
from test_profit_tax_ledger_postgresql import _account, seed_profit_company
from test_profit_tax_postgresql import api, rights
from tests.hr.payroll_migrated_evidence_fixtures import require_private_socket

pytestmark = pytest.mark.asyncio
WRITE = {"employees", "hr_changes", "payroll_periods", "fixed_asset_locations", "fixed_asset_responsible_persons"}
READ = set(TABLES) | WRITE | {
    "vat_declarations", "employment_contracts", "payroll_inputs", "payroll_calculations", "payroll_corrections",
    "payroll_statutory_results", "payroll_advances", "payroll_deduction_instructions",
}
VIEW = {"employees.read", "journal_entries.read", "reports.read", "accounts.read", "accounting.periods.read"}
EDIT = {"employees.manage", "journal_entries.create", "accounting.periods.manage"}


@pytest_asyncio.fixture(scope="module", autouse=True)
async def finance_runtime(_desk_runtime):
    """Temporarily add only missing access to the disposable test cluster, undo at teardown."""
    url = make_url(os.environ["ERP_TEST_OBSERVER_DATABASE_URL"])
    directory = require_private_socket(_desk_runtime, url)
    owner = create_async_engine(url, poolclass=NullPool)
    undo = []
    try:
        async with owner.begin() as conn:
            assert await conn.scalar(text("select current_database()")) == _desk_runtime.database
            assert await conn.scalar(text("show data_directory")) == str(directory / "pg")
            assert not await conn.scalar(text("show listen_addresses"))
            assert await conn.scalar(text("select version_num from alembic_version")) == "p21ex261214"
            for table in sorted(READ):
                assert table.isidentifier() and table.isascii()
                for privilege in (["SELECT", "INSERT"] if table in WRITE else ["SELECT"]):
                    if not await conn.scalar(text("SELECT has_table_privilege('erp_user',:t,:p)"),
                                             {"t": table, "p": privilege}):
                        await conn.execute(text(f"GRANT {privilege} ON public.{table} TO erp_user"))
                        undo.append(f"REVOKE {privilege} ON public.{table} FROM erp_user")
                if table in WRITE:
                    seq = await conn.scalar(text("SELECT pg_get_serial_sequence(:t,'id')"), {"t": table})
                    if seq and not await conn.scalar(text(
                            "SELECT has_sequence_privilege('erp_user',:s,'USAGE')"), {"s": seq}):
                        assert seq == "public." + table + "_id_seq"
                        await conn.execute(text(f"GRANT USAGE ON SEQUENCE {seq} TO erp_user"))
                        undo.append(f"REVOKE USAGE ON SEQUENCE {seq} FROM erp_user")
        try:
            yield
        finally:
            async with owner.begin() as conn:
                for command in reversed(undo):
                    await conn.execute(text(command))
    finally:
        await owner.dispose()


def target(result, view, cid, method="get", period=None):
    raw = result["urls"][view][method]
    path = raw.replace("{company_id}", str(cid)).replace(f"/companies/{MID}/", f"/companies/{cid}/")
    assert path.startswith(f"/companies/{cid}/")
    if view == "payroll/register":
        path = path.replace("/27/register", f"/{period}/register")
    if view == "vat/register":
        parts = urlsplit(path)
        # The JS sample is built before we insert the accounts into PostgreSQL.
        params = dict(parse_qsl(parts.query), as_of=datetime.now(timezone.utc).isoformat())
        path = parts.path + "?" + urlencode(params)
    if view in ("reports/trial", "assets/movement"):
        path += "?date_from=2026-12-01&date_to=2026-12-31"
    return "https://example.test/api/v1" + path


@pytest.fixture(autouse=True)
def bind_report_engine(desk_db, monkeypatch):
    # Movement reports use an independent read-only snapshot instead of the get_db dependency.
    # Share the same socket-only URL, with no pooled connections between test event loops.
    assert fixed_asset_reports.engine.url == desk_db.bind.url
    monkeypatch.setattr(fixed_asset_reports, "engine", desk_db.bind)


async def test_finance_forms_real_lookups_and_reports(desk_db, result):
    db = desk_db
    company, actor = await seed_profit_company(db)
    cid = company.id
    await rights(db, company, actor, VIEW | EDIT)
    ids = {code: (await _account(db, cid, code)).id for code in ("104", "131", "92", "641", "643", "644", "702")}
    await db.commit()
    data = deepcopy(result["inputs"])
    data["ledger/journal"]["entry_date"] = "2026-12-02"
    for line, code in zip(data["ledger/journal"]["lines"], ["92", "131"], strict=True):
        line["account_id"] = ids[code]
    async with api(db, company, actor) as client:
        async def submit(view, status=201):
            response = await client.post(target(result, view, cid, "post"), json=data[view])
            assert response.status_code == status, (view, response.text[:280])
            return response.json()

        period = await submit("ledger/periods")
        assert period["status"] == "open" and period["end_date"] == "2026-12-31"
        await submit("ledger/periods", 409)
        draft = await submit("ledger/journal")
        assert draft["status"] == "draft" and len(draft["lines"]) == 2
        pay = await submit("payroll/periods")
        assert pay["end_date"] == "2028-02-29" and pay["status"] == "draft"
        employee = await submit("payroll/employees")
        await submit("payroll/employees", 409)
        group = await submit("assets/groups")
        location = await submit("assets/locations")
        responsible = await submit("assets/responsible")
        data["assets/cards"].update(asset_group_id=group["id"], location_id=location["id"],
                                    responsible_person_id=responsible["id"], asset_account_id=ids["104"],
                                    accumulated_depreciation_account_id=ids["131"],
                                    depreciation_expense_account_id=ids["92"])
        card = await submit("assets/cards")
        assert card["status"] == "draft"
        rows = {}
        for view in result["urls"]:
            response = await client.get(target(result, view, cid, period=pay["id"]))
            assert response.status_code == 200, (view, response.text[:280])
            rows[view] = response.json()
        assert rows["payroll/register"]["rows"] == [] and not rows["payroll/register"]["complete"]
        assert rows["payroll/employees"][0]["id"] == employee["id"]
        assert rows["assets/movement"]["lines"][0]["asset_number"] == card["asset_number"]
        assert not rows["vat/register"]["register"] and rows["vat/register"]["matched"]
        assert rows["budget/plans"]["plans"] == [] and rows["reports/catalog"]["reports"]
        assert len(rows["ledger/journal"]) == 1 and not Decimal(rows["reports/trial"]["total_period_debit"])

    assert await db.scalar(select(HRChange.changed_by).where(
        HRChange.company_id == cid, HRChange.entity_type == "employee", HRChange.entity_id == employee["id"])) == actor.id
    assert await db.scalar(select(FixedAsset.expected_output).where(
        FixedAsset.company_id == cid, FixedAsset.id == card["id"])) == Decimal("480.000001")
    assert not await db.scalar(select(JournalEntry.id).where(
        JournalEntry.company_id == cid, JournalEntry.status == "posted"))


async def test_finance_routes_deny_foreign_read_and_viewer_writes(desk_db, result):
    db = desk_db
    company, actor = await seed_profit_company(db)
    foreign, _ = await seed_profit_company(db)
    await rights(db, company, actor, VIEW)
    await db.commit()
    async with api(db, company, actor) as client:
        for view, body in result["inputs"].items():
            response = await client.post(target(result, view, company.id, "post"), json=body)
            assert response.status_code == 403, (view, response.text[:180])
        for view in result["urls"]:
            response = await client.get(target(result, view, foreign.id, period=1))
            assert response.status_code == 403, (view, response.text[:180])

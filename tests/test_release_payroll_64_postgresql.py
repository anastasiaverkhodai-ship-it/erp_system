"""Regression on the actual 291 install, including data upgrade of the previous chart."""
from datetime import date, time, datetime
from decimal import Decimal as D
import os
from pathlib import Path
import secrets
from zoneinfo import ZoneInfo

import pytest
import pytest_asyncio
from sqlalchemy import select, text
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine
from sqlalchemy.pool import NullPool

from app.models.account import Account
from app.services.accounting_account_role_resolver import (
    AccountingRoleAccountInvalidError, resolve_company_account_roles,
)
from app.services.accounting_account_roles import AccountingAccountRole as Role
from app.services.company_chart_of_accounts_seeding_service import (
    CompanyChartOfAccountsConflictError, CompanyChartOfAccountsMismatchError,
    seed_company_chart_of_accounts, upgrade_payroll_tax_subaccount,
)
from app.services.payroll_tax_remittance_service import ROLES, recognized_tax
from scripts.release_setup import load_profile, _populate
from tests.hr.payroll_migrated_evidence_fixtures import require_private_socket
from app.models.accounting_period import AccountingPeriod
from app.models.employee import EmployeeStatus
from app.models.employment_contract import WorkArrangement, EmploymentContractStatus
from app.models.payroll_statutory import PayrollStatutoryComponent as Component
from app.schemas.employee_salary_rate import SalaryRateCreate
from app.schemas.payroll import PayrollPeriodCreate, PayrollInputCreate
from app.schemas.time_attendance import (WorkScheduleCreate, WorkScheduleDayInput,
    EmploymentScheduleAssignmentCreate, AttendanceCreate)
from app.services.control_identity import _BIND
from app.services.employee_service import create_employee
from app.services.employee_salary_rate_service import create_salary_rate
from app.services.employment_structure_service import create_department, create_position, create_employment_contract
from app.services.time_attendance_service import create_work_schedule, create_schedule_assignment, create_attendance
from app.services.payroll_period_service import create_payroll_period, finalize_payroll_period
from app.services.payroll_input_service import create_payroll_input
from app.services.payroll_calculation_service import calculate_payroll_input
from app.services.payroll_statutory_service import create_statutory_rate, calculate_payroll_statutory_result
from app.services.payroll_accounting_service import generate_and_post_payroll_journal_entry
from app.services.payroll_register_service import get_payroll_register

pytestmark = pytest.mark.asyncio


@pytest_asyncio.fixture
async def installed():
    if os.getenv("RUN_POSTGRES_E2E") != "1":
        pytest.skip("Disposable PostgreSQL required")
    reader = make_url(os.environ["DATABASE_URL"])
    owner = make_url(os.environ["ERP_TEST_OBSERVER_DATABASE_URL"])
    directory = require_private_socket(reader, owner)
    engine = create_async_engine(owner, poolclass=NullPool, hide_parameters=True)
    try:
        async with engine.connect() as conn:
            assert (await conn.execute(text("select current_database(), current_setting('data_directory'), "
                                            "current_setting('listen_addresses')"))).one() == (
                                                reader.database, str(directory / "pg"), "")
            assert not await conn.scalar(text("select exists(select from companies) or exists(select from users)"))
            try:
                async with AsyncSession(bind=conn, join_transaction_mode="create_savepoint",
                                        expire_on_commit=False) as db:
                    profile = load_profile(Path("docs/release_setup.example.json"))
                    ids = await _populate(db, profile, secrets.token_urlsafe(34))
                    cid, uid = ids["company_id"], ids["user_id"]
                    await db.execute(_BIND, {"actor": str(uid)})
                    yield db, cid, uid
            finally:
                await conn.rollback()
                assert not await conn.scalar(text("select exists(select from companies) or exists(select from users)"))
    finally:
        await engine.dispose()


async def _accounts(db, cid):
    return {a.code: a for a in await db.scalars(select(Account).where(Account.company_id == cid))}


async def test_real_291_payroll_ledger_and_register(installed):
    db, cid, uid = installed
    assert not await upgrade_payroll_tax_subaccount(session=db, company_id=cid)
    accounts = await _accounts(db, cid)
    assert not accounts["64"].is_postable
    assert accounts["641"].parent_id == accounts["642"].parent_id == accounts["64"].id
    assert all(accounts[code].is_postable for code in ("641", "642"))
    first = date(2026, 11, 1)
    last = date(2026, 11, 30)
    zone = ZoneInfo("Europe/Kyiv")
    args = dict(company_id=cid, created_by=uid)
    if not await db.scalar(select(AccountingPeriod.id).where(AccountingPeriod.company_id == cid,
            AccountingPeriod.year == 2026, AccountingPeriod.month == 11)):
        db.add(AccountingPeriod(company_id=cid, year=2026, month=11, start_date=first,
                                end_date=last, status="open", is_locked=False))
        await db.flush()
    # Synthetic rates from the repository's Phase 23 payroll example, only for this period.
    for category, amount in ((Component.PERSONAL_INCOME_TAX, ".18"), (Component.MILITARY_LEVY, ".05"),
                             (Component.UNIFIED_SOCIAL_CONTRIBUTION, ".22")):
        await create_statutory_rate(db, company_id=cid, component=category, rate=D(amount),
            effective_from=first, effective_to=last, actor_user_id=uid, source_reference="ДЕМО 11/2026")
    dept = await create_department(db, **args, code="DEMO", name="Офіс · Демонстрація", parent_id=None)
    schedule = await create_work_schedule(db, **args, data=WorkScheduleCreate(
        code="DEMO5", name="П’ятиденний робочий тиждень", timezone="Europe/Kyiv", days=[
        WorkScheduleDayInput(weekday=i, is_working_day=True, start_time=time(9), end_time=time(17))
        for i in range(1, 6)]))
    period = await create_payroll_period(db, **args, data=PayrollPeriodCreate(
        year=2026, month=11, start_date=first, end_date=last))
    inputs = []
    staff = [("Олена", "Бухгалтер", 32000), ("Максим", "Менеджер", 26000), ("Ірина", "Координатор", 22000)]
    for i, (name, role, amount) in enumerate(staff, start=1):
        person = await create_employee(db, **args, employee_number=f"DEMO-0{i}", first_name=name,
            last_name=f"Демо-{i}", middle_name=None, tax_number=None, birth_date=None,
            hire_date=first, termination_date=None, status=EmployeeStatus.ACTIVE, user_id=None)
        position = await create_position(db, **args, code=f"DEMO-{i}", name=role)
        contract = await create_employment_contract(db, **args, employee_id=person.id,
            contract_number=f"DEMO-11-{i}", contract_type="employment", department_id=dept.id,
            position_id=position.id, work_arrangement=WorkArrangement.FULL_TIME,
            start_date=first, end_date=None, status=EmploymentContractStatus.ACTIVE)
        await create_schedule_assignment(db, **args, contract_id=contract.id,
            data=EmploymentScheduleAssignmentCreate(work_schedule_id=schedule.id, effective_from=first))
        await create_salary_rate(db, **args, data=SalaryRateCreate(employment_contract_id=contract.id,
            rate_type="monthly", amount=D(amount), currency_code="UAH", effective_from=first))
        for day in range(1, 31):
            d = date(2026, 11, day)
            if d.weekday() < 5:
                await create_attendance(db, **args, data=AttendanceCreate(employment_contract_id=contract.id,
                    work_date=d, status="present", actual_start_at=datetime.combine(d, time(9), zone),
                    actual_end_at=datetime.combine(d, time(17), zone)))
        source = await create_payroll_input(db, **args, payroll_period_id=period.id,
            data=PayrollInputCreate(employment_contract_id=contract.id))
        assert source.worked_minutes == source.scheduled_minutes == 21 * 480
        inputs.append((source, amount))
    await finalize_payroll_period(db, company_id=cid, payroll_period_id=period.id, finalized_by=uid)
    for source, amount in inputs:
        calc = await calculate_payroll_input(db, company_id=cid, payroll_input_id=source.id, calculated_by=uid)
        tax = await calculate_payroll_statutory_result(db, company_id=cid, payroll_calculation_id=calc.id,
                                                      actor_user_id=uid)
        assert calc.gross_amount == amount and tax.net_amount == D(amount) * D(".77")
        entry = await generate_and_post_payroll_journal_entry(db, **args, payroll_calculation_id=calc.id)
        assert entry.status == "posted" and entry.entry_date == last
        again = await generate_and_post_payroll_journal_entry(db, **args, payroll_calculation_id=calc.id)
        assert again.id == entry.id
        legs = (await db.execute(text("""
            SELECT a.code, l.debit, l.credit FROM journal_entry_lines l
            JOIN accounts a ON a.id=l.account_id AND a.company_id=:cid
            WHERE l.journal_entry_id=:jid ORDER BY l.line_no
        """), {"cid": cid, "jid": entry.id})).all()
        assert legs == [
            ("92", amount, 0), ("92", amount * D(".22"), 0), ("66", 0, amount * D(".77")),
            ("641", 0, amount * D(".18")), ("642", 0, amount * D(".05")), ("65", 0, amount * D(".22")),
        ]
        resolved = await resolve_company_account_roles(db, company_id=cid, roles=ROLES.values())
        for component, multiplier in (("personal_income_tax", ".18"), ("military_levy", ".05")):
            assert await recognized_tax(db, company_id=cid, calculation_id=calc.id,
                                        component=component, payment_date=last, accounts=resolved) == amount * D(multiplier)
    report = await get_payroll_register(db, company_id=cid, payroll_period_id=period.id)
    assert report.complete and len(report.rows) == 3 and all(not row.issues for row in report.rows)
    assert sum(row.net_amount for row in report.rows) == 61600
    assert sum(row.paid_amount for row in report.rows) == 0


async def test_upgrade_exact_old_chart_is_idempotent_and_reversible(installed):
    db, cid, _ = installed
    accounts = await _accounts(db, cid)
    # Reconstruct the prior release inside this uncommitted synthetic installation.
    await db.delete(accounts.pop("642"))
    await db.flush()
    before = {k: v.id for k, v in accounts.items()}
    with pytest.raises(AccountingRoleAccountInvalidError):
        await resolve_company_account_roles(db, company_id=cid, roles=[Role.PAYROLL_PIT_PAYABLE])
    savepoint = await db.begin_nested()
    assert await upgrade_payroll_tax_subaccount(session=db, company_id=cid)
    await savepoint.rollback()
    assert "642" not in await _accounts(db, cid)
    assert await upgrade_payroll_tax_subaccount(session=db, company_id=cid)
    assert not await upgrade_payroll_tax_subaccount(session=db, company_id=cid)
    rows = await seed_company_chart_of_accounts(session=db, company_id=cid)
    assert {a.code: a.id for a in rows if a.code != "642"} == before
    assert (await _accounts(db, cid))["642"].parent_id == before["64"]


@pytest.mark.parametrize("defect", ["custom", "inactive", "mislinked", "synthetic", "blocked"])
async def test_conflict_never_reroutes_or_changes_a_chart(installed, defect):
    db, cid, _ = installed
    accounts = await _accounts(db, cid)
    if defect == "custom":
        accounts["642"].is_system = False
    elif defect == "inactive":
        accounts["641"].is_active = False
    elif defect == "mislinked":
        accounts["642"].parent_id = accounts["68"].id
    elif defect == "synthetic":
        accounts["64"].is_postable = True
    else:
        accounts["642"].is_postable = False
    await db.flush()
    with pytest.raises(AccountingRoleAccountInvalidError):
        await resolve_company_account_roles(db, company_id=cid, roles=[Role.PAYROLL_MILITARY_LEVY_PAYABLE])
    with pytest.raises((CompanyChartOfAccountsConflictError, CompanyChartOfAccountsMismatchError)):
        await upgrade_payroll_tax_subaccount(session=db, company_id=cid)
    assert not await db.scalar(text("select exists(select from journal_entries)"))

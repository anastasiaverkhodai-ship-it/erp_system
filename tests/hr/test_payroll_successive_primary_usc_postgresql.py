"""Successive primary contracts share one USC month using real salary sources.

All amounts, calendars and reviewed documents here are synthetic test evidence;
these PostgreSQL scenarios do not constitute independent normative approval.
"""
import asyncio
import os
from datetime import UTC, date, datetime, time, timedelta
from decimal import Decimal as D
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pytest
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from test_employee_foundation import employee_engine
from test_payroll_vacation_postgresql import _seed_identity
from payroll_verified_evidence_helper import verified_evidence
from app.models.employee_salary_rate import EmployeeSalaryRate
from app.models.employment_contract import EmploymentContract
from app.models.payroll import (
    PayrollCalculationLine, PayrollInput, PayrollInputSalarySlice, PayrollPeriod,
)
from app.models.payroll_statutory import (
    PayrollDatedStatutorySeal as Seal,
    PayrollStatutoryComponent as Component,
    PayrollStatutoryLineSource as Source,
    PayrollStatutoryResult as Result,
    PayrollStatutoryResultLine as Line,
)
from app.models.payroll_tax import PayrollStatutoryBaseRule
from app.schemas.time_attendance import (
    AttendanceCreate, EmploymentScheduleAssignmentCreate,
    WorkScheduleCreate, WorkScheduleDayInput,
)
from app.services.payroll_calculation_service import calculate_payroll_input
from app.services.payroll_statutory_service import (
    PayrollStatutoryValidationError,
    calculate_payroll_statutory_result,
    create_statutory_rate,
)
from app.services.time_attendance_service import (
    create_attendance, create_schedule_assignment, create_work_schedule,
)

pytestmark = [pytest.mark.asyncio, pytest.mark.skipif(
    os.getenv("RUN_POSTGRES_E2E") != "1", reason="PostgreSQL required")]

MON_FRI = (1, 2, 3, 4, 5)
MON_SAT = (1, 2, 3, 4, 5, 6)
START, END = date(2026, 9, 1), date(2026, 9, 30)
USC = Component.UNIFIED_SOCIAL_CONTRIBUTION.value


def _days(start, end):
    return [start + timedelta(days=index) for index in range((end - start).days + 1)]


async def _salary_calculation(db, month, contract, *, weekdays=MON_FRI,
                              absent_days=(), zero=False, salary=D("22000")):
    """Use the same frozen salary-source contract as dated-employee E2E."""
    norm = 480 * sum(day.isoweekday() in weekdays for day in _days(START, END))
    earned_days = [day for day in _days(contract.start_date, contract.end_date)
                   if day.isoweekday() in weekdays]
    scheduled = len(earned_days) * 480
    worked = 0 if zero else 480 * sum(day not in absent_days for day in earned_days)
    rate = EmployeeSalaryRate(
        company_id=month.company.id, employment_contract_id=contract.id,
        rate_type="monthly", amount=salary, currency_code="UAH",
        effective_from=contract.start_date, effective_to=contract.end_date,
        created_by=month.user.id,
    )
    payroll_input = PayrollInput(
        company_id=month.company.id, payroll_period_id=month.period.id,
        employment_contract_id=contract.id, monthly_norm_minutes=norm,
        scheduled_minutes=scheduled, worked_minutes=worked, created_by=month.user.id,
    )
    db.add_all([rate, payroll_input])
    await db.flush()
    db.add(PayrollInputSalarySlice(
        company_id=month.company.id, payroll_input_id=payroll_input.id,
        salary_rate_id=rate.id, salary_rate_type="monthly", salary_rate_amount=salary,
        currency_code="UAH", effective_from=contract.start_date,
        effective_to=contract.end_date, scheduled_minutes=scheduled, worked_minutes=worked,
    ))
    await db.flush()
    return await calculate_payroll_input(
        db, company_id=month.company.id, payroll_input_id=payroll_input.id,
        calculated_by=month.user.id, minimum_wage_context={
            "full_time_norm_minutes": norm,
            "norm_reference": "Synthetic confirmed September 2026 full-time calendar",
        },
    )


async def _setup_month(db, *, first_end=14, second_start=15, with_schedules=False,
                       calendars=(MON_FRI, MON_FRI), absent_days=(), zero_contracts=(),
                       floor=D("30000"), ceiling=D("40000"), calculate_second=True):
    company, user, employee, first = await _seed_identity(db)
    first.employment_kind = "primary"
    first.start_date, first.end_date = START, date(2026, 9, first_end)
    first.status = "ended"
    second = EmploymentContract(
        company_id=company.id, employee_id=employee.id, contract_number="SUCCESSIVE-2",
        contract_type="standard", work_arrangement="full_time", employment_kind="primary",
        start_date=date(2026, 9, second_start), end_date=END, status="ended", created_by=user.id,
    )
    period = PayrollPeriod(
        company_id=company.id, year=2026, month=9, start_date=START, end_date=END,
        status="draft", created_by=user.id,
    )
    db.add_all([second, period])
    await db.flush()
    month = SimpleNamespace(company=company, user=user, employee=employee,
                            period=period, contracts=[first, second], calculations=[])
    if with_schedules:
        for index, (contract, weekdays) in enumerate(zip(month.contracts, calendars)):
            schedule = await create_work_schedule(
                db, company_id=company.id, created_by=user.id,
                data=WorkScheduleCreate(
                    code=f"SUCCESSIVE-{index}", name="Synthetic confirmed USC calendar",
                    timezone="Europe/Kyiv", days=[
                        WorkScheduleDayInput(weekday=day, is_working_day=True,
                                             start_time=time(9), end_time=time(17))
                        for day in weekdays
                    ],
                ),
            )
            await create_schedule_assignment(
                db, company_id=company.id, contract_id=contract.id, created_by=user.id,
                data=EmploymentScheduleAssignmentCreate(
                    work_schedule_id=schedule.id, effective_from=contract.start_date,
                    effective_to=contract.end_date,
                ),
            )
            for day in _days(contract.start_date, contract.end_date):
                if day.isoweekday() not in weekdays:
                    continue
                absent = day in absent_days or index in zero_contracts
                await create_attendance(
                    db, company_id=company.id, created_by=user.id,
                    data=AttendanceCreate(
                        employment_contract_id=contract.id, work_date=day,
                        status="absent" if absent else "present",
                        actual_start_at=None if absent else datetime.combine(
                            day, time(9), tzinfo=ZoneInfo("Europe/Kyiv")),
                        actual_end_at=None if absent else datetime.combine(
                            day, time(17), tzinfo=ZoneInfo("Europe/Kyiv")),
                    ),
                )
    period.status, period.finalized_by, period.finalized_at = "finalized", user.id, datetime.now(UTC)
    for component, rate in ((Component.PERSONAL_INCOME_TAX, ".18"),
                            (Component.MILITARY_LEVY, ".05"),
                            (Component.UNIFIED_SOCIAL_CONTRIBUTION, ".22")):
        await create_statutory_rate(
            db, company_id=company.id, component=component, rate=D(rate),
            effective_from=date(2026, 1, 1), effective_to=None, actor_user_id=user.id,
        )
    db.add(PayrollStatutoryBaseRule(
        company_id=company.id, component=USC, employment_kind="primary",
        base_mode="gross", benefit_amount=0, minimum_base_amount=floor,
        maximum_base_amount=ceiling, exemption_applies=False,
        rule_code="SYNTHETIC_SUCCESSIVE_USC", rule_version="1",
        effective_from=date(2026, 1, 1), created_by=user.id,
    ))
    await db.flush()
    for index, (contract, weekdays) in enumerate(zip(month.contracts, calendars)):
        if index == 1 and not calculate_second:
            continue
        month.calculations.append(await _salary_calculation(
            db, month, contract, weekdays=weekdays, absent_days=absent_days,
            zero=index in zero_contracts,
        ))
    return month


async def _calculate(db, month, calculation, *, actor=None):
    return await calculate_payroll_statutory_result(
        db, company_id=month.company.id, payroll_calculation_id=calculation.id,
        actor_user_id=month.user.id if actor is None else actor,
    )


async def _snapshot(db, company_id):
    """Read stored values, not potentially stale ORM identities."""
    snapshot = {}
    for model in (Result, Line, Source, Seal):
        table = model.__table__
        rows = await db.execute(select(table).where(table.c.company_id == company_id)
                                .order_by(*table.primary_key.columns))
        snapshot[table.name] = [tuple(row) for row in rows]
    return snapshot


async def _usc_lines(db, month):
    return list((await db.scalars(select(Line).where(
        Line.company_id == month.company.id, Line.component == USC,
    ).order_by(Line.id))).all())


async def _assert_sources(db, month):
    rows = (await db.execute(select(Source, Line, PayrollCalculationLine).join(
        Line, Line.id == Source.statutory_line_id,
    ).join(PayrollCalculationLine, PayrollCalculationLine.id == Source.payroll_calculation_line_id)
        .where(Source.company_id == month.company.id))).all()
    assert len(rows) == 3 * len(month.calculations)
    calculations = {calculation.id: calculation for calculation in month.calculations}
    for source, statutory_line, salary_line in rows:
        assert salary_line.line_type == "salary"
        assert salary_line.payroll_calculation_id in calculations
        assert source.source_amount == salary_line.amount
        assert (source.income_effective_from, source.income_effective_to) == (
            salary_line.source_effective_from, salary_line.source_effective_to)
        result = await db.get(Result, statutory_line.payroll_statutory_result_id)
        assert result.payroll_calculation_id == salary_line.payroll_calculation_id


@pytest.mark.parametrize("reverse_order", [False, True])
async def test_contiguous_primary_month_consumes_floor_once_and_retries_unchanged(
        employee_engine, reverse_order):
    async with AsyncSession(employee_engine, expire_on_commit=False) as db:
        month = await _setup_month(db)
        order = list(reversed(month.calculations)) if reverse_order else month.calculations
        results = {calculation.id: await _calculate(db, month, calculation) for calculation in order}
        assert [calculation.gross_amount for calculation in month.calculations] == [D("10000"), D("12000")]
        assert [results[calculation.id].employer_contribution_amount
                for calculation in month.calculations] == [D("3960"), D("2640")]
        assert sum(result.net_amount for result in results.values()) == D("16940")
        usc = await _usc_lines(db, month)
        assert sum(line.base_amount for line in usc) == D("30000")
        assert sum(line.minimum_base_amount_applied is not None for line in usc) == 1
        await _assert_sources(db, month)
        before = await _snapshot(db, month.company.id)
        assert len(before[Seal.__tablename__]) == 2
        for calculation in reversed(order):
            assert (await _calculate(db, month, calculation)).id == results[calculation.id].id
        assert await _snapshot(db, month.company.id) == before


@pytest.mark.parametrize("first_end,second_start,weekdays,absent_days,gets_floor", [
    (11, 14, MON_FRI, (), True),
    (11, 15, MON_FRI, (), False),
    (11, 14, MON_FRI, (date(2026, 9, 17),), False),
    (11, 14, MON_SAT, (), False),
    (12, 14, MON_SAT, (), True),
    (10, 12, (2, 4, 6), (), True),
], ids=["weekend-gap", "working-day-gap", "missing-attendance",
        "six-day-working-gap", "six-day-sunday-gap", "shift-calendar-gap"])
async def test_gaps_use_actual_full_month_schedule_and_attendance(
        employee_engine, first_end, second_start, weekdays, absent_days, gets_floor):
    async with AsyncSession(employee_engine, expire_on_commit=False) as db:
        month = await _setup_month(
            db, first_end=first_end, second_start=second_start, with_schedules=True,
            calendars=(weekdays, weekdays), absent_days=absent_days,
        )
        for calculation in reversed(month.calculations):
            await _calculate(db, month, calculation)
        gross = sum(calculation.gross_amount for calculation in month.calculations)
        usc = await _usc_lines(db, month)
        expected_base = D("30000") if gets_floor else gross
        assert sum(line.base_amount for line in usc) == expected_base
        assert sum(line.amount for line in usc) == (expected_base * D(".22")).quantize(D(".01"))
        assert sum(line.minimum_base_amount_applied is not None for line in usc) == int(gets_floor)
        await _assert_sources(db, month)


@pytest.mark.parametrize("case,kwargs,message", [
    ("overlap", {"first_end": 15}, "Overlapping primary contracts"),
    ("missing-peer", {"calculate_second": False}, "Calculate all employee contracts"),
    ("missing-schedule", {"first_end": 11, "second_start": 14}, "verified work schedule"),
    ("conflicting-schedules", {"first_end": 11, "second_start": 14,
                              "with_schedules": True, "calendars": (MON_SAT, MON_FRI)},
     "Conflicting USC working-day schedules"),
])
async def test_invalid_employee_month_refuses_without_partial_statutory_rows(
        employee_engine, case, kwargs, message):
    async with AsyncSession(employee_engine, expire_on_commit=False) as db:
        month = await _setup_month(db, **kwargs)
        before = await _snapshot(db, month.company.id)
        assert all(not rows for rows in before.values())
        with pytest.raises(PayrollStatutoryValidationError, match=message):
            await _calculate(db, month, month.calculations[0])
        assert await _snapshot(db, month.company.id) == before
        assert await db.scalar(select(month.company.id)) == month.company.id


async def test_successive_contracts_consume_one_employee_ceiling(employee_engine):
    async with AsyncSession(employee_engine, expire_on_commit=False) as db:
        month = await _setup_month(db, floor=None, ceiling=D("15000"))
        for calculation in reversed(month.calculations):
            await _calculate(db, month, calculation)
        usc = await _usc_lines(db, month)
        assert sorted(line.base_amount for line in usc) == [D("5000"), D("10000")]
        assert sum(line.amount for line in usc) == D("3300")
        assert all(line.maximum_base_amount_applied == D("15000") for line in usc)
        assert all(line.minimum_base_amount_applied is None for line in usc)
        await _assert_sources(db, month)


@pytest.mark.parametrize("zero_contracts,expected_base,floor_count", [
    ((0,), D("30000"), 1), ((1,), D("30000"), 1), ((0, 1), D("0"), 0),
])
async def test_zero_income_primary_preserves_single_floor_and_never_taxes_zero_month(
        employee_engine, zero_contracts, expected_base, floor_count):
    async with AsyncSession(employee_engine, expire_on_commit=False) as db:
        month = await _setup_month(db, zero_contracts=zero_contracts)
        for calculation in reversed(month.calculations):
            result = await _calculate(db, month, calculation)
            if not calculation.gross_amount:
                assert result.net_amount == 0
        usc = await _usc_lines(db, month)
        assert sum(line.base_amount for line in usc) == expected_base
        assert sum(line.amount for line in usc) == expected_base * D(".22")
        assert sum(line.minimum_base_amount_applied is not None for line in usc) == floor_count
        await _assert_sources(db, month)


async def test_verified_reduced_rate_peer_keeps_actual_bases_without_monthly_floor(employee_engine):
    async with AsyncSession(employee_engine, expire_on_commit=False) as db:
        month = await _setup_month(db)
        evidence = await verified_evidence(
            db, company_id=month.company.id, employee_id=month.employee.id,
            created_by=month.user.id, entitlement_type="individual_rate", entitlement_code=USC,
            valid_from=date(2026, 9, 15), valid_to=date(2026, 12, 31),
        )
        reduced = await create_statutory_rate(
            db, company_id=month.company.id, component=Component.UNIFIED_SOCIAL_CONTRIBUTION,
            rate=D(".0841"), effective_from=date(2026, 9, 15), effective_to=date(2026, 12, 31),
            employee_id=month.employee.id, tax_evidence_id=evidence.id,
            source_reference="Synthetic verified disability certificate for E2E only",
            actor_user_id=month.user.id,
        )
        for calculation in reversed(month.calculations):
            await _calculate(db, month, calculation)
        usc = await _usc_lines(db, month)
        assert {(line.base_amount, line.rate) for line in usc} == {
            (D("10000"), D(".22")), (D("12000"), D(".0841")),
        }
        assert sum(line.amount for line in usc) == D("3209.20")
        assert all(line.minimum_base_amount_applied is None for line in usc)
        assert next(line for line in usc if line.rate == D(".0841")).source_rate_id == reduced.id
        await _assert_sources(db, month)


async def test_new_peer_requires_month_correction_and_preserves_saved_result(employee_engine):
    async with AsyncSession(employee_engine, expire_on_commit=False) as db:
        month = await _setup_month(db)
        first = await _calculate(db, month, month.calculations[0])
        before = await _snapshot(db, month.company.id)
        with pytest.raises(PayrollStatutoryValidationError, match="Saved peer taxes differ"):
            async with db.begin_nested():
                peer = EmploymentContract(
                    company_id=month.company.id, employee_id=month.employee.id,
                    contract_number="NEW-INTERNAL-PEER", contract_type="standard",
                    work_arrangement="part_time", employment_kind="internal_secondary",
                    start_date=START, end_date=END, status="ended", created_by=month.user.id,
                )
                db.add(peer)
                await db.flush()
                await _salary_calculation(db, month, peer, salary=D("11000"))
                await _calculate(db, month, month.calculations[1])
        assert await _snapshot(db, month.company.id) == before
        assert await db.scalar(select(EmploymentContract.id).where(
            EmploymentContract.company_id == month.company.id,
            EmploymentContract.contract_number == "NEW-INTERNAL-PEER",
        )) is None
        assert (await _calculate(db, month, month.calculations[0])).id == first.id
        second = await _calculate(db, month, month.calculations[1])
        assert first.employer_contribution_amount + second.employer_contribution_amount == D("6600")
        await _assert_sources(db, month)


async def test_database_write_failure_rolls_back_without_changing_saved_peer(employee_engine):
    async with AsyncSession(employee_engine, expire_on_commit=False) as db:
        month = await _setup_month(db)
        first = await _calculate(db, month, month.calculations[0])
        before = await _snapshot(db, month.company.id)
        # A genuine PostgreSQL foreign-key failure occurs inside the writer's
        # savepoint; the caller transaction and already sealed peer must survive.
        with pytest.raises(IntegrityError, match="fk_payroll_statutory_results_calculated_by"):
            await _calculate(db, month, month.calculations[1], actor=2147483647)
        assert await _snapshot(db, month.company.id) == before
        second = await _calculate(db, month, month.calculations[1])
        assert second.employer_contribution_amount == D("2640")
        assert (await _calculate(db, month, month.calculations[0])).id == first.id
        after = await _snapshot(db, month.company.id)
        for table_name, retained_rows in before.items():
            assert all(row in after[table_name] for row in retained_rows)
        await _assert_sources(db, month)


async def test_unclassified_peer_refuses_before_writing_statutory_results(employee_engine):
    async with AsyncSession(employee_engine, expire_on_commit=False) as db:
        month = await _setup_month(db)
        peer = EmploymentContract(
            company_id=month.company.id, employee_id=month.employee.id,
            contract_number="UNCLASSIFIED-PEER", contract_type="standard",
            work_arrangement="part_time", start_date=START, end_date=END,
            status="ended", created_by=month.user.id,
        )
        db.add(peer)
        await db.flush()
        # Set NULL after insertion so the model's primary default cannot fill it.
        peer.employment_kind = None
        await db.flush()
        before = await _snapshot(db, month.company.id)
        with pytest.raises(PayrollStatutoryValidationError,
                           match="Classify all employee contracts before aggregate monthly taxation"):
            await _calculate(db, month, month.calculations[0])
        assert await _snapshot(db, month.company.id) == before
        assert all(not rows for rows in before.values())


async def test_concurrent_primary_results_and_duplicate_request_share_one_monthly_floor(employee_engine):
    sessions = async_sessionmaker(employee_engine, expire_on_commit=False)
    async with sessions() as db:
        month = await _setup_month(db)
        company_id, actor_id = month.company.id, month.user.id
        first_id, second_id = [calculation.id for calculation in month.calculations]
        # Other connections must see both complete income snapshots before any
        # of them begins allocating the shared monthly floor.
        await db.commit()

    ready = asyncio.Barrier(3)

    async def calculate_and_commit(calculation_id):
        async with sessions() as db:
            async with db.begin():
                await ready.wait()
                result = await calculate_payroll_statutory_result(
                    db, company_id=company_id, payroll_calculation_id=calculation_id,
                    actor_user_id=actor_id,
                )
                return result.id

    tasks = [asyncio.create_task(calculate_and_commit(calculation_id))
             for calculation_id in (first_id, second_id, first_id)]
    try:
        first_result_id, second_result_id, repeated_result_id = await asyncio.wait_for(
            asyncio.gather(*tasks), timeout=30,
        )
    finally:
        # A failed assertion/query or timeout must not leave a worker holding
        # the company lock while the isolated schema fixture tears down.
        for task in tasks:
            if not task.done():
                task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
    assert first_result_id == repeated_result_id
    assert first_result_id != second_result_id

    async with sessions() as db:
        results = list((await db.scalars(select(Result).where(
            Result.company_id == company_id,
        ))).all())
        assert {result.payroll_calculation_id: result.id for result in results} == {
            first_id: first_result_id, second_id: second_result_id,
        }
        assert len(results) == 2
        for result in results:
            lines = list((await db.scalars(select(Line).where(
                Line.company_id == company_id, Line.payroll_statutory_result_id == result.id,
            ))).all())
            assert len(lines) == 3
            assert {line.component for line in lines} == {component.value for component in Component}
        usc = await _usc_lines(db, month)
        assert sum(line.base_amount for line in usc) == D("30000")
        assert sum(line.amount for line in usc) == D("6600")
        assert sum(line.minimum_base_amount_applied is not None for line in usc) == 1
        assert sum(result.employer_contribution_amount for result in results) == D("6600")
        await _assert_sources(db, month)
        before = await _snapshot(db, company_id)
        assert len(before[Result.__tablename__]) == 2
        assert len(before[Seal.__tablename__]) == 2
        assert len(before[Line.__tablename__]) == 6
        assert len(before[Source.__tablename__]) == 6
        await db.commit()

    # Replay in a new transaction after every concurrent result has committed.
    async with sessions() as db:
        async with db.begin():
            assert (await _calculate(db, month, month.calculations[0])).id == first_result_id
            assert (await _calculate(db, month, month.calculations[1])).id == second_result_id
    async with sessions() as db:
        assert await _snapshot(db, company_id) == before
        await _assert_sources(db, month)

"""Historical 1600 UAH examples from before native PSP, including later corrections.

Use the actual p13taxpol261207 child database and pinned statutory writers.
The synthetic entitlement only checks retained arithmetic and source history.
Current generic-claim refusal is isolated in test_payroll_tax_policy_scope_current_postgresql.
"""
import os
from datetime import UTC, date, datetime, time
from decimal import Decimal as D

import pytest
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession

from payroll_historical_tax_policy_fixture import historical_tax_engine
import test_payroll_tax_policy_corrections_postgresql as tax
from app.models.payroll_tax import PayrollEmployeeTaxProfile as Profile
from app.models.payroll_tax_policy_correction import PayrollCalculationTaxPolicyBinding as Binding
from app.models.time_attendance import AttendanceRecord, WorkSchedule, WorkScheduleDay, EmploymentScheduleAssignment

pytestmark = [pytest.mark.asyncio, pytest.mark.skipif(
    os.getenv("RUN_POSTGRES_E2E") != "1", reason="Isolated PostgreSQL required")]


async def _assert_inherited_profile(db, case, request, calculation, result):
    binding = await db.scalar(select(Binding).where(
        Binding.company_id == case.company.id, Binding.calculation_id == calculation.id))
    assert binding.scope_id == request.id
    profile = await db.scalar(select(Profile).where(
        Profile.company_id == case.company.id, Profile.correction_scope_id == request.id))
    # Resolve the fixture's reflected line mapper while the historical
    # context is active, including when helpers were imported earlier.
    Line = tax.Line
    assert "source_psp_decision_id" not in Line.__table__.c
    assert "psp_legacy_accepted" not in tax.Result.__table__.c
    lines = list((await db.scalars(select(Line).where(
        Line.company_id == case.company.id,
        Line.payroll_statutory_result_id == result.id))).all())
    pit = [line for line in lines if line.component == tax.PIT]
    assert pit and {line.source_tax_profile_id for line in pit} == {profile.id}
    assert sum(line.benefit_amount_applied for line in pit) == D("1600")
    assert profile.id != case.profiles[0].id
    return lines


async def test_public_minimum_wage_revision_inherits_reviewed_tax_policy_after_legal_reversal(historical_tax_engine):
    from app.services.accounting_reversal import reverse_journal_entry
    from app.services.payroll_accounting_service import get_payroll_accounting_journal
    from app.services.payroll_correction_source_evidence_service import capture_payroll_correction_source
    from app.services.payroll_correction_recalculation_service import recalculate_minimum_wage_correction

    async with AsyncSession(historical_tax_engine, expire_on_commit=False) as db:
        # Unposted original -> full new accrual permits the normal public
        # reversal path. Signed difference journals are intentionally protected.
        case = await tax._setup(db, posted=False)
        request = await tax._request(db, case)
        application = await tax._apply(db, case, request)
        await db.commit()
        calculations, taxes, _ = await tax._new_rows(db, application)
        original = calculations[0]
        assert taxes[0].net_amount == D("17228")
        journal = await get_payroll_accounting_journal(
            db, company_id=case.company.id, payroll_calculation_id=original.id)
        reversal = await reverse_journal_entry(
            db, company_id=case.company.id, journal_entry_id=journal.id,
            reversal_date=tax.CORRECTED_ON, reversed_by=case.user.id)
        assert reversal.reversal_of_id == journal.id
        await db.commit()
        # Snapshot after the authorized reversal; the correction must preserve
        # every existing salary, tax, policy and now-reversed journal row.
        before = await tax._rows(db, case.company.id, tax.HISTORY_MODELS)
        key, reason = "inherit-minimum-context", "SYNTHETIC corrected calendar reference"
        evidence = await capture_payroll_correction_source(
            db, company_id=case.company.id, original_payroll_calculation_id=original.id,
            request_key=key, reason=reason)
        assert evidence["source_evidence_complete"] is True
        args = dict(company_id=case.company.id, original_payroll_calculation_id=original.id,
                    calculated_by=case.user.id, request_key=key, reason=reason,
                    expected_source_fingerprint_sha256=evidence["source_fingerprint_sha256"],
                    corrected_minimum_wage_context={"full_time_norm_minutes": 11040,
                        "norm_reference": "SYNTHETIC independently confirmed revised calendar"})
        new, link = await recalculate_minimum_wage_correction(db, **args)
        result = await tax.calculate_payroll_statutory_result(
            db, company_id=case.company.id, payroll_calculation_id=new.id, actor_user_id=case.user.id)
        assert new.revision == 3 and new.gross_amount == D("22000")
        assert result.net_amount == D("17228")
        await _assert_inherited_profile(db, case, request, new, result)
        await db.commit()  # Includes inherited binding and provenance guards.
        again, same_link = await recalculate_minimum_wage_correction(db, **args)
        assert (again.id, same_link.id) == (new.id, link.id)
        assert (await tax.calculate_payroll_statutory_result(
            db, company_id=case.company.id, payroll_calculation_id=new.id,
            actor_user_id=case.user.id)).id == result.id
        await tax._retained(db, case.company.id, before)
        assert len(list((await db.scalars(select(Binding.id).where(
            Binding.company_id == case.company.id))).all())) == 2


async def test_reviewed_attendance_revision_inherits_tax_policy_and_preserves_paid_history(
        historical_tax_engine, monkeypatch):
    from app.schemas.payroll_attendance_correction import AttendanceCorrectionCreate
    from app.services.payroll_attendance_correction_service import (
        request_attendance_correction, apply_attendance_correction, effective_attendance_changes,
    )
    from app.services.payroll_sick_settlement_service import sick_settlement_summary

    # Revision 066 already ran during the historical child's actual upgrade.
    # Require both active deferred checks; installing them again is invalid.
    async with historical_tax_engine.connect() as conn:
        guards = (await conn.execute(text("""
            SELECT c.relname
              FROM pg_trigger t JOIN pg_class c ON c.oid=t.tgrelid
              JOIN pg_namespace n ON n.oid=c.relnamespace
             WHERE n.nspname='public' AND t.tgname='attendance_review_complete'
               AND t.tgenabled IN ('O','A') AND t.tgdeferrable AND t.tginitdeferred
               AND t.tgfoid='public.erp_attendance_correction_complete()'::regprocedure
        """))).scalars().all()
        assert sorted(guards)==["payroll_attendance_corrections","payroll_sick_correction_applications"]
    real_seed = tax._seed_identity
    day = date(2026, 9, 10)

    async def seed_with_original_attendance(db):
        identity = await real_seed(db)
        company, actor, _, contract = identity
        schedule = WorkSchedule(company_id=company.id, code="SYNTHETIC-5-DAY",
            name="Synthetic eight-hour weekdays", timezone="UTC", created_by=actor.id)
        db.add(schedule)
        await db.flush()
        for weekday in range(1, 8):
            db.add(WorkScheduleDay(company_id=company.id, work_schedule_id=schedule.id,
                weekday=weekday, is_working_day=weekday <= 5,
                start_time=time(9) if weekday <= 5 else None,
                end_time=time(17) if weekday <= 5 else None, break_minutes=0))
        db.add(EmploymentScheduleAssignment(company_id=company.id,
            employment_contract_id=contract.id, work_schedule_id=schedule.id,
            effective_from=date(2026, 1, 1), created_by=actor.id))
        await db.flush()
        db.add(AttendanceRecord(company_id=company.id, employment_contract_id=contract.id,
            work_date=day, status="present", worked_minutes=480,
            actual_start_at=datetime(2026, 9, 10, 9, tzinfo=UTC),
            actual_end_at=datetime(2026, 9, 10, 17, tzinfo=UTC),
            source="manual", created_by=actor.id))
        await db.flush()
        return identity

    # Prepare the actual historical row before inputs, finalization and first
    # payroll; do not insert/alter historical attendance after it is frozen.
    monkeypatch.setattr(tax, "_seed_identity", seed_with_original_attendance)
    async with AsyncSession(historical_tax_engine, expire_on_commit=False) as db:
        case = await tax._setup(db, paid_fraction=D(1))
        request = await tax._request(db, case)
        application = await tax._apply(db, case, request)
        await db.commit()
        calculations, _, _ = await tax._new_rows(db, application)
        before = await tax._rows(db, case.company.id, tax.HISTORY_MODELS)
        attendance_before = await tax._rows(db, case.company.id, (AttendanceRecord,))
        correction = await request_attendance_correction(
            db, company_id=case.company.id, actor_id=case.user.id,
            data=AttendanceCorrectionCreate(
                calculation_id=calculations[0].id, correction_date=date(2026, 10, 29),
                request_key="inherit-attendance", reason="SYNTHETIC documented absence correction",
                document_reference="SYNTHETIC independently reviewed corrected timesheet",
                days=[dict(work_date=day, status="absent", worked_minutes=0)]))
        corrected = await apply_attendance_correction(
            db, company_id=case.company.id, request_id=correction.id, actor_id=case.reviewer.id)
        new_calculations, new_taxes, _ = await tax._new_rows(db, corrected)
        new, result = new_calculations[0], new_taxes[0]
        assert new.revision == 3 and new.gross_amount == D("21000")
        assert result.net_amount == D("16458")  # (21000 - 1600) * .18 + 1050 levy.
        await _assert_inherited_profile(db, case, request, new, result)
        state = await sick_settlement_summary(
            db, company_id=case.company.id, calculation_id=new.id, as_of=date(2026, 10, 29))
        assert state["employee_settled"] == D("16940")
        assert state["employee_due"] == 0 and state["employee_overpayment"] == D("482")
        await db.commit()  # Tax inheritance and actual attendance completion checks.
        assert (await apply_attendance_correction(
            db, company_id=case.company.id, request_id=correction.id,
            actor_id=case.reviewer.id)).id == corrected.id
        await tax._retained(db, case.company.id, before)
        assert await tax._rows(db, case.company.id, (AttendanceRecord,)) == attendance_before
        projection = await effective_attendance_changes(
            db, company_id=case.company.id, contract_id=case.contracts[0].id)
        assert projection[day]["worked_minutes"] == 0
        assert len(list((await db.scalars(select(Binding.id).where(
            Binding.company_id == case.company.id))).all())) == 2

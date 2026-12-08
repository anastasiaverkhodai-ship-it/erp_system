"""Historical tax-policy correction E2E with frozen salary and real settlements.

Every identity, salary, benefit amount and document is SYNTHETIC test data.
Passing these tests does not provide external normative approval.
"""
import asyncio
import os
from datetime import UTC, date, datetime
from decimal import Decimal as D
from types import SimpleNamespace
from uuid import uuid4

import pytest
import pytest_asyncio
from sqlalchemy import insert, select, text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from test_employee_foundation import employee_engine
from payroll_historical_tax_policy_fixture import historical_tax_engine
from test_payroll_vacation_postgresql import _seed_identity
from test_payroll_correction_basis_postgresql import protect
from test_payroll_sick_correction_preview_postgresql import install_revision_guards
from payroll_verified_evidence_helper import verified_evidence
from app.models.account import Account
from app.models.accounting_period import AccountingPeriod
from app.models.bank_account import BankAccount
from app.models.employee_salary_rate import EmployeeSalaryRate
from app.models.employment_contract import EmploymentContract
from app.models.journal_entry import JournalEntry
from app.models.payroll import (
    PayrollCalculation, PayrollCalculationLine, PayrollInput, PayrollInputSalarySlice, PayrollPeriod,
)
from app.models.payroll_correction import PayrollCorrection
from app.models.payroll_disbursement import PayrollDisbursement
from app.models.payroll_sick_correction_application import (
    PayrollSickCorrectionApplication as Application, PayrollSickPayrollRevision as Revision,
)
from app.models.payroll_statutory import (
    PayrollDatedStatutorySeal as Seal, PayrollStatutoryComponent as Component,
    PayrollStatutoryLineSource as Source, PayrollStatutoryResult as Result,
    PayrollStatutoryResultLine as Line,
)
from app.models.payroll_tax import PayrollEmployeeTaxProfile as Profile, PayrollStatutoryBaseRule as Rule
from app.models.payroll_tax_policy_correction import (
    PayrollTaxPolicyCorrectionRequest as Request, PayrollTaxPolicyCorrectionReview as Review,
    PayrollCalculationTaxPolicyBinding as Binding,
)
from app.models.user import User
from app.schemas.payroll_tax_policy import TaxProfileCreate, TaxBaseRuleCreate
from app.schemas.payroll_tax_policy_correction import TaxPolicyCorrectionCreate
from app.services.payroll_accounting_service import generate_and_post_payroll_journal_entry
from app.services.payroll_calculation_service import calculate_payroll_input
from app.services.payroll_disbursement_service import (
    create_payroll_disbursement, generate_and_post_payroll_disbursement_journal,
)
from app.services.payroll_sick_settlement_service import sick_settlement_summary
from app.services.payroll_statutory_service import calculate_payroll_statutory_result, create_statutory_rate
from app.services.payroll_tax_policy_service import create_tax_profile, create_tax_base_rule
from app.services.payroll_tax_policy_correction_service import (
    request_tax_policy_correction, apply_tax_policy_correction,
)

pytestmark = [pytest.mark.asyncio, pytest.mark.skipif(
    os.getenv("RUN_POSTGRES_E2E") != "1", reason="PostgreSQL required")]
START, END, CORRECTED_ON = date(2026, 9, 1), date(2026, 9, 30), date(2026, 10, 28)
PIT, USC = "personal_income_tax", "unified_social_contribution"
BENEFIT = "SYNTHETIC_TAX_CORRECTION_BENEFIT"
HISTORY_MODELS = (
    PayrollInput, PayrollInputSalarySlice, EmployeeSalaryRate,
    PayrollCalculation, PayrollCalculationLine, Result, Line, Source, Seal,
    Profile, Rule, PayrollDisbursement, JournalEntry,
)
APPLICATION_MODELS = (
    PayrollCalculation, PayrollCalculationLine, PayrollCorrection, Result, Line, Source, Seal,
    Profile, Rule, Application, Revision, Review, Binding, JournalEntry,
)


def _migration(filename):
    from importlib.util import module_from_spec, spec_from_file_location
    from pathlib import Path
    path = Path(__file__).resolve().parents[2] / "alembic" / "versions" / filename
    spec = spec_from_file_location("tax_policy_e2e_" + filename, path)
    module = module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


async def _install_guard_migration(engine, filename):
    from contextlib import ExitStack
    from unittest.mock import patch
    from alembic import op
    from alembic.migration import MigrationContext
    from alembic.operations import Operations
    module = _migration(filename)
    async with engine.begin() as conn:
        def install(sync):
            with Operations.context(MigrationContext.configure(sync)), ExitStack() as stack:
                # Current metadata already creates all tables/columns/checks.
                # Run actual deployed SQL functions and triggers unchanged.
                for name in ("create_table", "add_column", "alter_column", "drop_constraint",
                             "create_foreign_key", "create_check_constraint", "create_unique_constraint"):
                    stack.enter_context(patch.object(op, name))
                execute = op.execute

                def isolated_execute(statement, *args, **kwargs):
                    sql = str(statement).strip()
                    if sql.startswith(("GRANT ", "REVOKE ")):
                        return None  # This isolated schema test never changes shared role ACLs.
                    if sql.startswith("CREATE TABLE payroll_dated_statutory_seals"):
                        return None  # Already present from current metadata.
                    return execute(statement, *args, **kwargs)

                stack.enter_context(patch.object(op, "execute", isolated_execute))
                module.upgrade()
        await conn.run_sync(install)


@pytest_asyncio.fixture
async def tax_engine(employee_engine):
    # Use the deployed source freeze, review, immutability and deferred complete
    # application checks, rather than relying on metadata-only FK constraints.
    await protect(employee_engine)
    await install_revision_guards(employee_engine)
    for filename in ("13d4a7b8c045_dated_statutory_immutability.py",
                     "13d4a7b8c046_dated_statutory_seals.py",
                     "p13taxpol261207_historical_tax_policy_corrections.py"):
        await _install_guard_migration(employee_engine, filename)
    yield employee_engine


async def _rows(db, company_id, models):
    result = {}
    for model in models:
        table = model.__table__
        rows = await db.execute(select(table).where(table.c.company_id == company_id)
                                .order_by(*table.primary_key.columns))
        result[table.name] = [tuple(row) for row in rows]
    return result


async def _retained(db, company_id, before):
    after = await _rows(db, company_id, HISTORY_MODELS)
    for table, rows in before.items():
        assert all(row in after[table] for row in rows), table


async def _setup(db, *, peers=False, posted=True, paid_fraction=D(0),
                 split_midmonth=False, initial_benefit=False):
    company, user, employee, contract = await _seed_identity(db)
    contract.employment_kind = "primary"
    employee.payment_iban = "UA213223130000026007233566001"
    reviewer = User(email=f"tax-policy-reviewer-{uuid4().hex}@example.test",
                    password_hash="synthetic-test-only", first_name="Independent", last_name="Reviewer",
                    is_active=True)
    period = PayrollPeriod(company_id=company.id, year=2026, month=9,
                           start_date=START, end_date=END, status="draft", created_by=user.id)
    db.add_all([reviewer, period])
    await db.flush()
    case = SimpleNamespace(company=company, user=user, employee=employee, reviewer=reviewer,
                           period=period, contracts=[contract], calculations=[], taxes=[],
                           profiles=[], usc_rules=[], payments=[], journals=[], inputs=[])
    case.evidence = await verified_evidence(
        db, company_id=company.id, employee_id=employee.id, created_by=user.id,
        entitlement_type="benefit", entitlement_code=BENEFIT, valid_from=START, valid_to=END,
    )
    if peers:
        secondary = EmploymentContract(
            company_id=company.id, employee_id=employee.id, contract_number="SYNTHETIC-PEER",
            contract_type="standard", employment_kind="internal_secondary", work_arrangement="part_time",
            start_date=date(2026, 1, 1), status="active", created_by=user.id,
        )
        db.add(secondary)
        await db.flush()
        case.contracts.append(secondary)
    for index, employment in enumerate(case.contracts):
        worked = 10560 if index == 0 else 5280
        rate = EmployeeSalaryRate(company_id=company.id, employment_contract_id=employment.id,
                                  rate_type="monthly", amount=22000, currency_code="UAH",
                                  effective_from=date(2026, 1, 1), created_by=user.id)
        source = PayrollInput(company_id=company.id, payroll_period_id=period.id,
                              employment_contract_id=employment.id, monthly_norm_minutes=10560,
                              scheduled_minutes=worked, worked_minutes=worked, created_by=user.id)
        db.add_all([rate, source])
        await db.flush()
        slices = [(START, END, worked)]
        if split_midmonth:
            first_minutes = 4800 if index == 0 else 2400
            slices = [(START, date(2026, 9, 14), first_minutes),
                      (date(2026, 9, 15), END, worked - first_minutes)]
        for start, end, minutes in slices:
            db.add(PayrollInputSalarySlice(
                company_id=company.id, payroll_input_id=source.id, salary_rate_id=rate.id,
                salary_rate_type="monthly", salary_rate_amount=22000, currency_code="UAH",
                effective_from=start, effective_to=end, scheduled_minutes=minutes, worked_minutes=minutes,
            ))
        await db.flush()
        case.inputs.append(source)
        values = dict(employment_contract_id=employment.id, category="standard",
                      effective_from=date(2026, 1, 1))
        if initial_benefit and index == 0:
            values.update(category="benefit_eligible", benefit_code=BENEFIT,
                          tax_evidence_id=case.evidence.id, effective_from=START, effective_to=END)
        case.profiles.append(await create_tax_profile(
            db, company_id=company.id, created_by=user.id, data=TaxProfileCreate(**values),
        ))
        case.usc_rules.append(await create_tax_base_rule(
            db, company_id=company.id, created_by=user.id, data=TaxBaseRuleCreate(
                component=USC, employment_kind=employment.employment_kind, base_mode="gross",
                maximum_base_amount=D("40000"), rule_code="SYNTHETIC_USC", rule_version="1",
                effective_from=date(2026, 1, 1)),
        ))
    case.benefit_rule = await create_tax_base_rule(
        db, company_id=company.id, created_by=user.id, data=TaxBaseRuleCreate(
            component=PIT, tax_profile_category="benefit_eligible", base_mode="gross_after_benefit",
            benefit_amount=D("1600"), benefit_income_limit=D("40000"),
            rule_code="SYNTHETIC_PSP", rule_version="1", effective_from=date(2026, 1, 1)),
    )
    # All income source membership is assembled while draft. The production
    # calculation API requires finalization, and 026--028 freeze it on first use.
    period.status, period.finalized_by, period.finalized_at = "finalized", user.id, datetime.now(UTC)
    await db.flush()
    for source in case.inputs:
        calculation = await calculate_payroll_input(
            db, company_id=company.id, payroll_input_id=source.id, calculated_by=user.id,
            minimum_wage_context={"full_time_norm_minutes": 10560,
                                  "norm_reference": "SYNTHETIC confirmed full-time September calendar"},
        )
        assert calculation.minimum_wage_assessment["correction_basis"]["seal"] == "creation-028-v1"
        case.calculations.append(calculation)
    for component, rate in ((Component.PERSONAL_INCOME_TAX, ".18"), (Component.MILITARY_LEVY, ".05"),
                            (Component.UNIFIED_SOCIAL_CONTRIBUTION, ".22")):
        await create_statutory_rate(db, company_id=company.id, component=component, rate=D(rate),
                                   effective_from=date(2026, 1, 1), effective_to=None, actor_user_id=user.id)
    for calculation in case.calculations:
        case.taxes.append(await calculate_payroll_statutory_result(
            db, company_id=company.id, payroll_calculation_id=calculation.id, actor_user_id=user.id))
    # Original ordinary monthly results intentionally have no dated source links.
    assert not list((await db.scalars(select(Source.id).where(Source.company_id == company.id))).all())
    accounts = {}
    for code in ("92", "94", "378", "66", "64", "65", "311"):
        kind = "expense" if code in ("92", "94") else "asset" if code in ("378", "311") else "liability"
        account = Account(company_id=company.id, code=code, name="Synthetic payroll " + code,
                          account_type=kind, normal_balance="credit" if kind == "liability" else "debit",
                          is_postable=True, is_system=True, is_active=True)
        db.add(account)
        await db.flush()
        accounts[code] = account.id
    for month in (9, 10):
        db.add(AccountingPeriod(company_id=company.id, year=2026, month=month,
                                start_date=date(2026, month, 1), end_date=date(2026, month, 30 if month == 9 else 31),
                                status="open", is_locked=False))
    case.bank = BankAccount(company_id=company.id, name="Synthetic payroll bank", account_number=uuid4().hex,
                            currency_code="UAH", accounting_account_id=accounts["311"], is_active=True)
    db.add(case.bank)
    await db.flush()
    for calculation, tax in zip(case.calculations, case.taxes):
        if posted:
            case.journals.append(await generate_and_post_payroll_journal_entry(
                db, company_id=company.id, payroll_calculation_id=calculation.id, created_by=user.id))
        if paid_fraction:
            assert posted
            payment = await create_payroll_disbursement(
                db, company_id=company.id, payroll_calculation_id=calculation.id,
                bank_account_id=case.bank.id, amount=(tax.net_amount * paid_fraction).quantize(D(".01")),
                payment_date=END, created_by=user.id, request_key=f"synthetic-paid-{calculation.id}",
            )
            await generate_and_post_payroll_disbursement_journal(
                db, company_id=company.id, payroll_disbursement_id=payment.id, created_by=user.id)
            case.payments.append(payment)
    return case


def _profile_change(case, *, category="benefit_eligible", predecessor=None):
    value = dict(employment_contract_id=case.contracts[0].id, category=category,
                 supersedes_id=case.profiles[0].id if predecessor is None else predecessor,
                 effective_from=START, effective_to=END)
    if category == "benefit_eligible":
        value.update(benefit_code=BENEFIT, tax_evidence_id=case.evidence.id)
    return value


def _request_data(case, *, key="synthetic-tax-policy", anchor=None, profiles=None, rules=None):
    return TaxPolicyCorrectionCreate(
        calculation_id=anchor or case.calculations[0].id, request_key=key,
        reason="SYNTHETIC independently documented historical tax correction",
        correction_date=CORRECTED_ON, evidence_reference="SYNTHETIC correction order and entitlement review",
        evidence_date=date(2026, 10, 27),
        changes={"profiles": [_profile_change(case)] if profiles is None and rules is None else (profiles or []),
                 "rules": rules or []},
    )


async def _request(db, case, data=None):
    return await request_tax_policy_correction(db, company_id=case.company.id,
                                               data=data or _request_data(case), actor_id=case.user.id)


async def _apply(db, case, request):
    return await apply_tax_policy_correction(db, company_id=case.company.id,
                                            request_id=request.id, actor_id=case.reviewer.id)


async def _new_rows(db, application):
    calculations = list((await db.scalars(select(PayrollCalculation).where(
        PayrollCalculation.id.in_(application.payroll_calculation_ids)).order_by(PayrollCalculation.employment_contract_id))).all())
    taxes = list((await db.scalars(select(Result).where(
        Result.payroll_calculation_id.in_(application.payroll_calculation_ids)).order_by(Result.payroll_calculation_id))).all())
    lines = list((await db.scalars(select(Line).where(
        Line.payroll_statutory_result_id.in_([tax.id for tax in taxes])).order_by(Line.id))).all())
    return calculations, taxes, lines


@pytest.mark.parametrize("posted,paid_fraction", [
    (False, D(0)), (True, D(0)), (True, D(".5")), (True, D(1)),
], ids=["unposted", "posted", "part-paid", "fully-paid"])
async def test_standard_to_benefit_preserves_original_salary_taxes_and_actual_payments(
        historical_tax_engine, posted, paid_fraction):
    async with AsyncSession(historical_tax_engine, expire_on_commit=False) as db:
        case = await _setup(db, posted=posted, paid_fraction=paid_fraction)
        before = await _rows(db, case.company.id, HISTORY_MODELS)
        request = await _request(db, case)
        assert request.source_snapshot["calculation_ids"] == [case.calculations[0].id]
        assert request.source_snapshot["calculations"][0]["reconstructed_plan"]
        assert (await _request(db, case)).id == request.id
        from app.services.payroll_tax_policy_correction_source import capture_tax_policy_correction_source
        _, _, _, fresh = await capture_tax_policy_correction_source(
            db, company_id=case.company.id, data=TaxPolicyCorrectionCreate.model_validate(request.payload))
        assert fresh == request.source_snapshot  # Reloading numeric scales cannot make a request stale.
        application = await _apply(db, case, request)
        assert (await _apply(db, case, request)).id == application.id
        calculations, taxes, lines = await _new_rows(db, application)
        assert [row.gross_amount for row in calculations] == [D("22000")]
        assert [row.revision for row in calculations] == [2]
        assert taxes[0].net_amount == D("17228")
        assert sum(line.benefit_amount_applied for line in lines if line.component == PIT) == D("1600")
        corrected_profile = await db.scalar(select(Profile).where(Profile.correction_scope_id == request.id))
        assert corrected_profile.supersedes_id == case.profiles[0].id
        assert next(line for line in lines if line.component == PIT).source_tax_profile_id == corrected_profile.id
        binding = await db.scalar(select(Binding).where(Binding.calculation_id == calculations[0].id))
        assert binding.scope_id == request.id
        state = await sick_settlement_summary(db, company_id=case.company.id,
            calculation_id=calculations[0].id, as_of=CORRECTED_ON)
        paid = D("16940") * paid_fraction
        assert state["employee_settled"] == paid
        assert state["employee_due"] == D("17228") - paid
        revisions = list((await db.scalars(select(Revision).where(Revision.application_id == application.id))).all())
        assert len(revisions) == int(posted)
        if posted:
            assert revisions[0].net_delta == D("288") and revisions[0].journal_entry_id is not None
        await _retained(db, case.company.id, before)
        # Read-only reconstruction must never add provenance to old taxes.
        original_lines = select(Line.id).where(Line.payroll_statutory_result_id == case.taxes[0].id)
        assert not list((await db.scalars(select(Source.id).where(Source.statutory_line_id.in_(original_lines)))).all())
        await db.commit()
        assert (await _apply(db, case, request)).id == application.id
        await _retained(db, case.company.id, before)


async def test_second_correction_restores_standard_without_changing_paid_history(historical_tax_engine):
    async with AsyncSession(historical_tax_engine, expire_on_commit=False) as db:
        case = await _setup(db, paid_fraction=D(1))
        before = await _rows(db, case.company.id, HISTORY_MODELS)
        first_request = await _request(db, case)
        first = await _apply(db, case, first_request)
        profile = await db.scalar(select(Profile).where(Profile.correction_scope_id == first_request.id))
        second_request = await _request(db, case, _request_data(
            case, key="synthetic-restored-standard", anchor=first.payroll_calculation_ids[0],
            profiles=[_profile_change(case, category="standard", predecessor=profile.id)],
        ))
        assert second_request.parent_scope_id == first_request.id
        second = await _apply(db, case, second_request)
        calculations, taxes, _ = await _new_rows(db, second)
        assert calculations[0].revision == 3 and taxes[0].net_amount == D("16940")
        edge = await db.scalar(select(Revision).where(Revision.application_id == second.id))
        assert edge.net_delta == D("-288")
        state = await sick_settlement_summary(db, company_id=case.company.id,
            calculation_id=calculations[0].id, as_of=CORRECTED_ON)
        assert state["employee_settled"] == D("16940")
        assert state["employee_due"] == state["employee_overpayment"] == 0
        await _retained(db, case.company.id, before)
        await db.commit()


async def test_complete_employee_month_gets_one_benefit_across_primary_and_secondary(historical_tax_engine):
    async with AsyncSession(historical_tax_engine, expire_on_commit=False) as db:
        case = await _setup(db, peers=True, paid_fraction=D(1))
        before = await _rows(db, case.company.id, HISTORY_MODELS)
        request = await _request(db, case)
        assert set(request.source_snapshot["calculation_ids"]) == {row.id for row in case.calculations}
        application = await _apply(db, case, request)
        calculations, taxes, lines = await _new_rows(db, application)
        assert len(calculations) == len(taxes) == 2
        assert sum(row.gross_amount for row in calculations) == D("33000")
        assert sum(row.net_amount for row in taxes) == D("25698")
        assert sum(line.benefit_amount_applied for line in lines if line.component == PIT) == D("1600")
        assert sum(line.amount for line in lines if line.component == PIT) == D("5652")
        assert set((await db.scalars(select(Binding.scope_id).where(
            Binding.calculation_id.in_(application.payroll_calculation_ids)))).all()) == {request.id}
        states = [await sick_settlement_summary(db, company_id=case.company.id,
            calculation_id=row.id, as_of=CORRECTED_ON) for row in calculations]
        assert sum(state["employee_due"] for state in states) == D("288")
        await _retained(db, case.company.id, before)
        await db.commit()


@pytest.mark.parametrize("mode,expected_usc,delta", [
    ("floor", D("6600"), D("1760")),
    ("ceiling", D("3300"), D("-1540")),
    ("same-money", D("4840"), D(0)),
])
async def test_usc_only_changes_require_signed_journal_even_with_zero_net_delta(
        historical_tax_engine, mode, expected_usc, delta):
    async with AsyncSession(historical_tax_engine, expire_on_commit=False) as db:
        case = await _setup(db, paid_fraction=D(1))
        old = case.usc_rules[0]
        rule = dict(component=USC, employment_kind="primary", base_mode="gross", supersedes_id=old.id,
                    minimum_base_amount=D("30000") if mode == "floor" else None,
                    maximum_base_amount=D("15000") if mode == "ceiling" else D("40000"),
                    rule_code="SYNTHETIC_REVIEWED_USC", rule_version="2", effective_from=START, effective_to=END)
        before = await _rows(db, case.company.id, HISTORY_MODELS)
        request = await _request(db, case, _request_data(case, rules=[rule]))
        application = await _apply(db, case, request)
        _, taxes, lines = await _new_rows(db, application)
        assert taxes[0].net_amount == D("16940")
        assert taxes[0].employer_contribution_amount == expected_usc
        edge = await db.scalar(select(Revision).where(Revision.application_id == application.id))
        assert edge.net_delta == 0
        assert (edge.journal_entry_id is None) == (delta == 0)
        assert D(edge.replacement_financial["employer_contribution"]) - D(edge.original_financial["employer_contribution"]) == delta
        if not delta:
            assert edge.original_financial == edge.replacement_financial
        scoped = await db.scalar(select(Rule).where(Rule.correction_scope_id == request.id))
        assert scoped.supersedes_id == old.id
        assert next(line for line in lines if line.component == USC).source_base_rule_id == scoped.id
        await _retained(db, case.company.id, before)
        await db.commit()


@pytest.mark.parametrize("invalid", ["missing-evidence", "wrong-evidence-code", "foreign-contract",
                                     "outside-month", "overlap", "wrong-predecessor", "early-correction"])
async def test_invalid_request_never_creates_correction_or_changes_history(historical_tax_engine, invalid):
    async with AsyncSession(historical_tax_engine, expire_on_commit=False) as db:
        case = await _setup(db)
        payload = _request_data(case).model_dump(mode="json")
        profile = payload["changes"]["profiles"][0]
        if invalid == "missing-evidence":
            profile["tax_evidence_id"] = None
        elif invalid == "wrong-evidence-code":
            profile["benefit_code"] = "ANOTHER_SYNTHETIC_ENTITLEMENT"
        elif invalid == "foreign-contract":
            _, _, _, foreign = await _seed_identity(db)
            profile["employment_contract_id"] = foreign.id
        elif invalid == "outside-month":
            profile["effective_to"] = "2026-10-01"
        elif invalid == "overlap":
            payload["changes"]["profiles"].append(dict(profile))
        elif invalid == "wrong-predecessor":
            profile["supersedes_id"] += 1000000
        else:
            payload["correction_date"] = "2026-09-29"
            payload["evidence_date"] = "2026-09-28"
        before = await _rows(db, case.company.id, APPLICATION_MODELS + (Request,))
        with pytest.raises(ValueError):
            await _request(db, case, TaxPolicyCorrectionCreate(**payload))
        assert await _rows(db, case.company.id, APPLICATION_MODELS + (Request,)) == before


@pytest.mark.parametrize("invalid", ["self-review", "missing-predecessor", "changed-financial-state"])
async def test_invalid_apply_preserves_request_and_rolls_back_all_new_versions(historical_tax_engine, invalid):
    async with AsyncSession(historical_tax_engine, expire_on_commit=False) as db:
        case = await _setup(db, posted=invalid != "changed-financial-state")
        data = _request_data(case)
        if invalid == "missing-predecessor":
            data.changes.profiles[0].supersedes_id = None
        request = await _request(db, case, data)
        if invalid == "changed-financial-state":
            await generate_and_post_payroll_journal_entry(db, company_id=case.company.id,
                payroll_calculation_id=case.calculations[0].id, created_by=case.user.id)
        before = await _rows(db, case.company.id, APPLICATION_MODELS + (Request,))
        with pytest.raises(ValueError):
            await apply_tax_policy_correction(db, company_id=case.company.id, request_id=request.id,
                actor_id=case.user.id if invalid == "self-review" else case.reviewer.id)
        assert await _rows(db, case.company.id, APPLICATION_MODELS + (Request,)) == before


async def test_exact_request_replay_and_competing_request_become_stale(historical_tax_engine):
    async with AsyncSession(historical_tax_engine, expire_on_commit=False) as db:
        case = await _setup(db)
        first = await _request(db, case)
        assert (await _request(db, case)).id == first.id
        changed = _request_data(case).model_copy(update={"reason": "Different synthetic reviewed reason"})
        with pytest.raises(ValueError, match="Request key"):
            await _request(db, case, changed)
        competing = await _request(db, case, _request_data(case, key="competing-review"))
        app = await _apply(db, case, first)
        before = await _rows(db, case.company.id, APPLICATION_MODELS)
        with pytest.raises(ValueError, match="Current payroll|changed since"):
            await _apply(db, case, competing)
        assert await _rows(db, case.company.id, APPLICATION_MODELS) == before
        assert (await _apply(db, case, first)).id == app.id
        await db.commit()


async def test_failure_after_first_peer_financial_write_rolls_back_complete_application(historical_tax_engine, monkeypatch):
    import app.services.payroll_sick_correction_journal as journal_service
    async with AsyncSession(historical_tax_engine, expire_on_commit=False) as db:
        case = await _setup(db, peers=True, paid_fraction=D(1))
        request = await _request(db, case)
        before = await _rows(db, case.company.id, APPLICATION_MODELS + (Request,))
        original_builder = journal_service.build_sick_difference_journal
        calls = 0

        async def fail_second_peer(*args, **kwargs):
            nonlocal calls
            result = await original_builder(*args, **kwargs)
            calls += 1
            if calls == 2:
                raise RuntimeError("Injected second-peer financial failure")
            return result

        with monkeypatch.context() as patch:
            patch.setattr(journal_service, "build_sick_difference_journal", fail_second_peer)
            with pytest.raises(RuntimeError, match="second-peer financial failure"):
                await _apply(db, case, request)
        assert calls == 2
        assert await _rows(db, case.company.id, APPLICATION_MODELS + (Request,)) == before
        application = await _apply(db, case, request)
        assert len(application.payroll_calculation_ids) == 2
        await db.commit()


@pytest.mark.parametrize("competing", [False, True])
async def test_concurrent_apply_has_one_complete_employee_month_successor(historical_tax_engine, competing):
    sessions = async_sessionmaker(historical_tax_engine, expire_on_commit=False)
    async with sessions() as db:
        case = await _setup(db, peers=True, paid_fraction=D(1))
        first = await _request(db, case)
        second = await _request(db, case, _request_data(case, key="concurrent-competing")) if competing else first
        before = await _rows(db, case.company.id, HISTORY_MODELS)
        company_id, reviewer_id = case.company.id, case.reviewer.id
        await db.commit()
    barrier = asyncio.Barrier(2)

    async def execute(request_id):
        async with sessions() as db:
            try:
                async with db.begin():
                    await barrier.wait()
                    application = await apply_tax_policy_correction(
                        db, company_id=company_id, request_id=request_id, actor_id=reviewer_id)
                    return application.id
            except ValueError as exc:
                return str(exc)

    tasks = [asyncio.create_task(execute(identifier)) for identifier in (first.id, second.id)]
    try:
        outcomes = await asyncio.wait_for(asyncio.gather(*tasks), timeout=30)
    finally:
        for task in tasks:
            if not task.done():
                task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
    winners = [value for value in outcomes if isinstance(value, int)]
    assert len(set(winners)) == 1
    assert len(winners) == (1 if competing else 2)
    if competing:
        assert any(isinstance(value, str) and ("Current payroll" in value or "changed since" in value)
                   for value in outcomes)
    async with sessions() as db:
        applications = list((await db.scalars(select(Application).where(Application.company_id == company_id))).all())
        assert len(applications) == 1
        assert len(applications[0].payroll_calculation_ids) == 2
        assert len(list((await db.scalars(select(Review.id).where(Review.company_id == company_id))).all())) == 1
        assert len(list((await db.scalars(select(Binding.id).where(Binding.company_id == company_id))).all())) == 2
        _, taxes, lines = await _new_rows(db, applications[0])
        assert sum(tax.net_amount for tax in taxes) == D("25698")
        assert sum(line.benefit_amount_applied for line in lines if line.component == PIT) == D("1600")
        await _retained(db, company_id, before)


async def test_zero_difference_predecessor_cannot_be_followed_by_an_earlier_correction(historical_tax_engine):
    async with AsyncSession(historical_tax_engine, expire_on_commit=False) as db:
        case = await _setup(db, paid_fraction=D(1))
        db.add(AccountingPeriod(company_id=case.company.id, year=2026, month=11,
                                start_date=date(2026, 11, 1), end_date=date(2026, 11, 30),
                                status="open", is_locked=False))
        await db.flush()
        data = _request_data(case, profiles=[_profile_change(case, category="standard")])
        data.correction_date, data.evidence_date = date(2026, 11, 30), date(2026, 11, 29)
        request = await _request(db, case, data)
        application = await _apply(db, case, request)
        edge = await db.scalar(select(Revision).where(Revision.application_id == application.id))
        assert edge.net_delta == 0 and edge.journal_entry_id is None
        assert edge.original_financial == edge.replacement_financial
        profile = await db.scalar(select(Profile).where(Profile.correction_scope_id == request.id))
        await db.commit()
        earlier = _request_data(case, key="earlier-than-zero-predecessor",
                                anchor=application.payroll_calculation_ids[0],
                                profiles=[_profile_change(case, category="standard", predecessor=profile.id)])
        earlier.correction_date, earlier.evidence_date = date(2026, 11, 1), date(2026, 10, 31)
        before = await _rows(db, case.company.id, APPLICATION_MODELS + (Request,))
        with pytest.raises(ValueError, match="precede|chronolog|correction"):
            await _request(db, case, earlier)
        assert await _rows(db, case.company.id, APPLICATION_MODELS + (Request,)) == before


async def test_narrow_midmonth_profile_survives_next_rule_correction_and_reconstruction(historical_tax_engine):
    async with AsyncSession(historical_tax_engine, expire_on_commit=False) as db:
        case = await _setup(db, split_midmonth=True, paid_fraction=D(1))
        before = await _rows(db, case.company.id, HISTORY_MODELS)
        profile = _profile_change(case)
        profile["effective_from"] = date(2026, 9, 15)
        first_request = await _request(db, case, _request_data(case, profiles=[profile]))
        first = await _apply(db, case, first_request)
        first_calculations, first_taxes, first_lines = await _new_rows(db, first)
        assert first_taxes[0].net_amount == D("17228")
        assert sum(line.benefit_amount_applied for line in first_lines if line.component == PIT) == D("1600")
        scoped_profile = await db.scalar(select(Profile).where(Profile.correction_scope_id == first_request.id))
        assert scoped_profile.effective_from == date(2026, 9, 15)
        await db.commit()
        rule = dict(component=USC, employment_kind="primary", base_mode="gross",
                    supersedes_id=case.usc_rules[0].id, maximum_base_amount=D("15000"),
                    rule_code="SYNTHETIC_SECOND_CORRECTION", rule_version="2",
                    effective_from=START, effective_to=END)
        second_request = await _request(db, case, _request_data(
            case, key="rule-after-narrow-profile", anchor=first_calculations[0].id, rules=[rule]))
        assert second_request.parent_scope_id == first_request.id
        second = await _apply(db, case, second_request)
        calculations, taxes, lines = await _new_rows(db, second)
        assert calculations[0].revision == 3
        assert taxes[0].net_amount == D("17228")
        assert taxes[0].employer_contribution_amount == D("3300")
        assert sum(line.amount for line in lines if line.component == PIT) == D("3672")
        assert sum(line.benefit_amount_applied for line in lines if line.component == PIT) == D("1600")
        assert scoped_profile.id in {line.source_tax_profile_id for line in lines if line.component == PIT}
        assert not list((await db.scalars(select(Profile.id).where(Profile.correction_scope_id == second_request.id))).all())
        await _retained(db, case.company.id, before)
        await db.commit()


async def test_legacy_shared_benefit_with_zero_used_secondary_reconstructs_exact_native_policies(historical_tax_engine):
    async with AsyncSession(historical_tax_engine, expire_on_commit=False) as db:
        case = await _setup(db, peers=True, initial_benefit=True, paid_fraction=D(1))
        original_lines = list((await db.scalars(select(Line).where(
            Line.payroll_statutory_result_id.in_([tax.id for tax in case.taxes]), Line.component == PIT,
        ).order_by(Line.payroll_statutory_result_id))).all())
        assert [line.benefit_amount_applied for line in original_lines] == [D("1600"), D(0)]
        assert sum(tax.net_amount for tax in case.taxes) == D("25698")
        before = await _rows(db, case.company.id, HISTORY_MODELS)
        request = await _request(db, case, _request_data(
            case, profiles=[_profile_change(case, category="standard")]))
        application = await _apply(db, case, request)
        calculations, taxes, lines = await _new_rows(db, application)
        assert len(calculations) == 2 and sum(tax.net_amount for tax in taxes) == D("25410")
        assert sum(line.benefit_amount_applied for line in lines if line.component == PIT) == 0
        states = [await sick_settlement_summary(db, company_id=case.company.id,
            calculation_id=row.id, as_of=CORRECTED_ON) for row in calculations]
        assert sum(state["employee_settled"] for state in states) == D("25698")
        assert sum(state["employee_overpayment"] for state in states) == D("288")
        await _retained(db, case.company.id, before)
        await db.commit()


async def test_persisted_review_scope_and_tax_sources_reject_sql_changes_and_history_downgrade(historical_tax_engine):
    async with AsyncSession(historical_tax_engine, expire_on_commit=False) as db:
        case = await _setup(db)
        request = await _request(db, case)
        application = await _apply(db, case, request)
        await db.commit()  # Check all deferred completion guards before tampering.
        before = await _rows(db, case.company.id, APPLICATION_MODELS + (Request,))
        statements = (
            "UPDATE payroll_tax_policy_correction_requests SET request_key=request_key WHERE id=:request_id",
            "DELETE FROM payroll_tax_policy_correction_reviews WHERE request_id=:request_id",
            "UPDATE payroll_calculation_tax_policy_bindings SET scope_id=scope_id WHERE scope_id=:request_id",
            "UPDATE payroll_employee_tax_profiles SET benefit_code=benefit_code WHERE correction_scope_id=:request_id",
            "DELETE FROM payroll_statutory_line_sources WHERE company_id=:company_id",
        )
        for statement in statements:
            with pytest.raises(DBAPIError, match="[Ii]mmutable"):
                async with db.begin_nested():
                    await db.execute(text(statement), {"request_id": request.id, "company_id": case.company.id})
        # Even an otherwise exact copy cannot append policy rows after the
        # transaction which performed the independent review has committed.
        columns = [column for column in Profile.__table__.columns
                   if column.name not in {"id", "created_at", "updated_at"}]
        with pytest.raises(DBAPIError, match="review transaction"):
            async with db.begin_nested():
                await db.execute(insert(Profile).from_select(
                    [column.name for column in columns],
                    select(*columns).where(Profile.correction_scope_id == request.id),
                ))
        from alembic.migration import MigrationContext
        from alembic.operations import Operations
        migration = _migration("p13taxpol261207_historical_tax_policy_corrections.py")

        def downgrade(sync):
            with Operations.context(MigrationContext.configure(sync)):
                migration.downgrade()

        with pytest.raises(RuntimeError, match="Cannot discard"):
            async with db.begin_nested():
                await (await db.connection()).run_sync(downgrade)
        assert await _rows(db, case.company.id, APPLICATION_MODELS + (Request,)) == before
        assert (await _apply(db, case, request)).id == application.id

"""Positive PostgreSQL test for payroll correction source evidence."""

import os

from datetime import UTC, date, datetime
from decimal import Decimal

import pytest
from sqlalchemy import select, func, text
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import (
    AsyncSession,
    async_sessionmaker,
)

from payroll_source_proof_fixtures import employee_engine, payroll_source_proof_engine
from app.core.config import settings
from app.models.employee_salary_rate import EmployeeSalaryRate
from app.models.payroll import (
    PayrollPeriod,
    PayrollPeriodStatus,
    PayrollInput,
    PayrollInputSalarySlice,
    PayrollCalculation,
    PayrollCalculationLine,
)
from app.models.payroll_correction import PayrollCorrection
from app.services.payroll_correction_source_evidence_service import (
    capture_payroll_correction_source,
)
from tests.hr.test_payroll_correction_postgresql import (
    _required_values,
    _seed_identity,
)


@pytest.mark.asyncio
async def test_historical_salary_proof_postgresql(payroll_source_proof_engine):
    assert os.environ.get("RUN_POSTGRES_E2E") == "1"

    url = make_url(str(settings.database_url))
    assert url.get_backend_name() == "postgresql"
    assert (url.database or "").startswith("erp_r3_copy_")

    engine = payroll_source_proof_engine
    Session = async_sessionmaker(
        engine, class_=AsyncSession, expire_on_commit=False
    )

    try:
        async with Session() as db:
            assert await db.scalar(
                text("SELECT current_database()")
            ) == url.database

            company, actor, employee, contract = (
                await _seed_identity(db)
            )

            period = PayrollPeriod(
                **_required_values(
                    PayrollPeriod,
                    {
                        "company_id": company.id,
                        "year": 2096,
                        "month": 4,
                        "start_date": date(2096, 4, 1),
                        "end_date": date(2096, 4, 30),
                        "status": PayrollPeriodStatus.FINALIZED,
                        "finalized_at": datetime.now(UTC),
                        "finalized_by": actor.id,
                        "created_by": actor.id,
                    },
                )
            )
            db.add(period)
            await db.flush()

            # Exact fields confirmed by the existing ERP model.
            rate = EmployeeSalaryRate(
                company_id=company.id,
                employment_contract_id=contract.id,
                rate_type="hourly",
                amount=Decimal("100.00"),
                currency_code="UAH",
                effective_from=date(2096, 4, 1),
                effective_to=date(2096, 4, 30),
                created_by=actor.id,
            )
            db.add(rate)
            await db.flush()

            payroll_input = PayrollInput(
                **_required_values(
                    PayrollInput,
                    {
                        "company_id": company.id,
                        "payroll_period_id": period.id,
                        "employment_contract_id": contract.id,
                        "created_by": actor.id,
                        "scheduled_minutes": 6000,
                        "worked_minutes": 6000,
                    },
                )
            )
            db.add(payroll_input)
            await db.flush()

            salary_slice = PayrollInputSalarySlice(
                company_id=company.id,
                payroll_input_id=payroll_input.id,
                salary_rate_id=rate.id,
                salary_rate_type="hourly",
                salary_rate_amount=Decimal("100.00"),
                currency_code="UAH",
                effective_from=date(2096, 4, 1),
                effective_to=date(2096, 4, 30),
                scheduled_minutes=6000,
                worked_minutes=6000,
            )
            db.add(salary_slice)
            await db.flush()

            original = PayrollCalculation(
                **_required_values(
                    PayrollCalculation,
                    {
                        "company_id": company.id,
                        "payroll_period_id": period.id,
                        "payroll_input_id": payroll_input.id,
                        "employment_contract_id": contract.id,
                        "revision": 1,
                        "status": "calculated",
                        "currency_code": "UAH",
                        "gross_amount": Decimal("10000.00"),
                        "calculated_by": actor.id,
                    },
                )
            )
            db.add(original)
            await db.flush()

            line = PayrollCalculationLine(
                company_id=company.id,
                payroll_calculation_id=original.id,
                line_no=1,
                line_type="salary",
                description="Hourly salary",
                quantity=Decimal("100.0000"),
                rate=Decimal("100.0000"),
                amount=Decimal("10000.00"),
                currency_code="UAH",
                salary_rate_type="hourly",
                source_salary_rate_id=rate.id,
                source_effective_from=date(2096, 4, 1),
                source_effective_to=date(2096, 4, 30),
            )
            db.add(line)
            await db.flush()

            from app.services.payroll_correction_historical_salary_proof import (
                PayrollHistoricalSalaryProofError,
                verify_historical_salary_sources,
            )

            async def verify():
                return await verify_historical_salary_sources(
                    db,
                    company_id=company.id,
                    employment_contract_id=contract.id,
                    payroll_input_id=payroll_input.id,
                    payroll_calculation_id=original.id,
                )

            first = await verify()
            second = await verify()

            assert first == second
            assert first["salary_slice_count"] == 1
            assert first["salary_line_count"] == 1
            assert first["historical_salary_rate_count"] == 1

            assert (
                first["historical_salary_rate_references_verified"]
                is True
            )

            assert (
                first["complete_payroll_provenance_verified"]
                is False
            )

            assert (
                first["automatic_revision_creation_allowed"]
                is False
            )

            assert first["financial_execution_allowed"] is False

            print("HISTORICAL SALARY PROOF = PASS")
            print("DETERMINISTIC REPEAT = PASS")
            print("HISTORICAL RATE = VERIFIED")
            print("SALARY SLICE = VERIFIED")
            print("SALARY LINE REFERENCE = VERIFIED")

            original_rate_amount = rate.amount

            # Historical source freeze is now enforced by PostgreSQL.
            # A referenced rate must never be changed and restored.
            # Test the rejected mutation inside a savepoint instead.
            from sqlalchemy import text as _sql_text
            from sqlalchemy.exc import IntegrityError as _IntegrityError

            with pytest.raises(
                _IntegrityError,
                match="Historical payroll source is immutable",
            ):
                async with db.begin_nested():
                    await db.execute(
                        _sql_text(
                            "UPDATE employee_salary_rates "
                            "SET amount = :changed_amount "
                            "WHERE id = :rate_id "
                            "AND company_id = :company_id"
                        ),
                        {
                            "changed_amount": Decimal("120.00"),
                            "rate_id": rate.id,
                            "company_id": company.id,
                        },
                    )

            await db.refresh(rate)
            assert rate.amount == original_rate_amount

            restored = await verify()
            assert restored == first

            print("ALTERED HISTORICAL RATE = BLOCKED BY POSTGRESQL")
            print("RESTORED HISTORICAL RATE = PASS")

            calculation_count = await db.scalar(
                select(func.count(PayrollCalculation.id)).where(
                    PayrollCalculation.company_id == company.id,
                    PayrollCalculation.payroll_input_id
                    == payroll_input.id,
                )
            )

            correction_count = await db.scalar(
                select(func.count(PayrollCorrection.id)).where(
                    PayrollCorrection.company_id == company.id,
                )
            )

            assert calculation_count == 1
            assert correction_count == 0

            await db.refresh(original)

            assert original.revision == 1
            assert original.gross_amount == Decimal("10000.00")

            print("ORIGINAL PAYROLL = UNCHANGED")
            print("NEW REVISIONS = 0")
            print("CORRECTION LINKS = 0")

            original_id = original.id

            await db.rollback()

            leaked = await db.scalar(
                select(func.count(PayrollCalculation.id)).where(
                    PayrollCalculation.company_id == company.id,
                    PayrollCalculation.id == original_id,
                )
            )

            assert leaked == 0

            print("ROLLBACK ZERO-LEAK = PASS")
            print("FINANCIAL EXECUTION = BLOCKED")
            print("HISTORICAL SALARY POSTGRESQL E2E = PASS")

    finally:
        await engine.dispose()

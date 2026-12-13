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

from app.core.config import settings
from test_employee_foundation import employee_engine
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
async def test_additional_source_proof_empty_components_postgresql(employee_engine):
    assert os.environ.get("RUN_POSTGRES_E2E") == "1"

    url = make_url(str(settings.database_url))
    assert url.get_backend_name() == "postgresql"
    assert (url.database or "").startswith("erp_r3_copy_")

    if "host" in url.query:
        from payroll_migrated_evidence_fixtures import require_private_socket
        require_private_socket(url, make_url(os.environ["ERP_TEST_OBSERVER_DATABASE_URL"]))
    else:
        assert url.host in ("localhost", "127.0.0.1", "::1")
    assert url.username == "erp_user"

    # Seed only the app-owned disposable fixture schema. Public migration
    # ownership and ACLs remain unchanged; no privileged runtime connection.
    engine = employee_engine
    Session = async_sessionmaker(
        engine, class_=AsyncSession, expire_on_commit=False
    )

    try:
        async with Session() as db:
            assert await db.scalar(
                text("SELECT current_database()")
            ) == url.database

            assert await db.scalar(text("SELECT current_user")) == "erp_user"
            schema = await db.scalar(text("SELECT current_schema()"))
            assert schema.startswith("test_employee_")
            assert await db.scalar(text(
                "SELECT pg_get_userbyid(c.relowner) = current_user "
                "FROM pg_class c WHERE c.oid = 'companies'::regclass"
            ))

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

            from app.services.payroll_correction_additional_source_proof import (
                verify_additional_payroll_sources,
            )

            salary_slices = [salary_slice]

            async def verify():
                return await verify_additional_payroll_sources(
                    db,
                    company_id=company.id,
                    payroll_input=payroll_input,
                    period=period,
                    salary_slices=salary_slices,
                    original_payroll_calculation_id=original.id,
                )

            first = await verify()
            second = await verify()

            assert first == second
            assert first["current_source_values_reconciled"] is True
            assert first["historical_source_immutability_verified"] is False
            assert first["complete_payroll_provenance_verified"] is False
            assert first["automatic_revision_creation_allowed"] is False
            assert first["financial_execution_allowed"] is False

            expected_kinds = {
                "supplement",
                "vacation_pay",
                "sick_pay",
            }

            assert set(first["components"]) == expected_kinds

            for kind in sorted(expected_kinds):
                result = first["components"][kind]

                assert result["stored_line_count"] == 0
                assert result["derived_line_count"] == 0
                assert result["source_values_reconciled"] is True
                assert result["automatic_revision_creation_allowed"] is False

                print(kind.upper(), "EMPTY SOURCE CONTRACT = PASS")

            print("ADDITIONAL SOURCE RE-DERIVATION = PASS")
            print("DETERMINISTIC REPEAT = PASS")

            calculations = await db.scalar(
                select(func.count(PayrollCalculation.id)).where(
                    PayrollCalculation.company_id == company.id,
                    PayrollCalculation.payroll_input_id
                    == payroll_input.id,
                )
            )

            corrections = await db.scalar(
                select(func.count(PayrollCorrection.id)).where(
                    PayrollCorrection.company_id == company.id,
                )
            )

            assert calculations == 1
            assert corrections == 0

            await db.refresh(original)

            assert original.revision == 1
            assert original.gross_amount == Decimal("10000.00")

            print("ORIGINAL CALCULATION = UNCHANGED")
            print("NEW REVISIONS = 0")
            print("CORRECTION LINKS = 0")
            print("AUTOMATIC REVISION CREATION = BLOCKED")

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
            print("ADDITIONAL SOURCE POSTGRESQL E2E = PASS")

    finally:
        await engine.dispose()

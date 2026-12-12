"""A current assessment cannot acquire the historical fixture's 1600 benefit."""
import os
from decimal import Decimal as D

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from test_employee_foundation import employee_engine
from test_payroll_psp_claims_postgresql import psp_engine
import test_payroll_tax_policy_corrections_postgresql as tax
from test_payroll_tax_policy_corrections_postgresql import tax_engine
from app.models.payroll_psp import PayrollCalculationPSPBinding, PayrollPSPMonthlyDecision
from app.services.payroll_statutory_service import PayrollStatutoryValidationError

pytestmark = [pytest.mark.asyncio, pytest.mark.skipif(
    os.getenv("RUN_POSTGRES_E2E") != "1", reason="Isolated PostgreSQL required")]


async def test_new_assessment_rejects_generic_historical_benefit_without_claim(psp_engine):
    # Keep this in a separate module. The pre-cutover module fixture temporarily
    # loads committed pre-PSP writers against its own historical database.
    assert "source_psp_decision_id" in tax.Line.__table__.c
    assert "psp_legacy_accepted" in tax.Result.__table__.c
    async with AsyncSession(psp_engine, expire_on_commit=False) as db:
        with pytest.raises(PayrollStatutoryValidationError,
                           match="^NATIVE_PSP_CLAIM_REQUIRED_FOR_NEW_ENTITLEMENT$"):
            await tax._setup(db, posted=False, initial_benefit=True)

        # The verified generic profile, real salary and input still exist.
        # The failed statutory write must not leave a result or PSP binding.
        calc = (await db.scalars(select(tax.PayrollCalculation))).one()
        assert calc.gross_amount == D("22000") and calc.revision == 1
        salary = (await db.scalars(select(tax.PayrollCalculationLine).where(
            tax.PayrollCalculationLine.payroll_calculation_id == calc.id))).one()
        assert salary.line_type == "salary" and salary.source_salary_rate_id is not None
        assert salary.amount == calc.gross_amount
        profile = (await db.scalars(select(tax.Profile).where(
            tax.Profile.company_id == calc.company_id))).one()
        assert profile.category == "benefit_eligible" and profile.tax_evidence_id is not None
        rule = (await db.scalars(select(tax.Rule).where(
            tax.Rule.company_id == calc.company_id, tax.Rule.component == tax.PIT))).one()
        assert rule.benefit_amount == D("1600") and rule.benefit_income_limit == D("40000")
        for model in (tax.Result, tax.Line, tax.Source, tax.Binding, tax.PayrollCorrection,
                      PayrollPSPMonthlyDecision, PayrollCalculationPSPBinding):
            assert await db.scalar(select(model).where(model.company_id == calc.company_id)) is None

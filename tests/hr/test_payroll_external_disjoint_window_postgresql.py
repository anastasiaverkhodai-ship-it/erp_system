"""Real derivation with synthetic documents from a job starting after local exclusions."""
import os
from datetime import date
from decimal import Decimal as D

import pytest
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.payroll_sick_leave import PayrollSickLeaveCalculation as Sick
from app.schemas.payroll_insurance_evidence import InsuranceEvidenceCreate
from app.services.payroll_insurance_evidence_service import create_insurance_evidence, review_insurance_evidence
from app.services.payroll_sick_history_service import calculate_sick_from_history
from app.services.payroll_sick_leave_service import PayrollSickLeaveDerivationError
from test_employee_foundation import employee_engine
from test_payroll_excluded_insurance_reference_postgresql import excluded_setup
from test_payroll_external_first_day_window import certificate_window

pytestmark = [pytest.mark.asyncio, pytest.mark.skipif(
    os.getenv('RUN_POSTGRES_E2E') != '1', reason='Disposable PostgreSQL required')]


@pytest.mark.parametrize('case', ['short_gap', 'short'])
@pytest.mark.parametrize('child', [False, True])
async def test_other_job_started_after_locally_excluded_months(employee_engine, case, child):
    async with AsyncSession(employee_engine, expire_on_commit=False) as db:
        company, user, contract, leave, reviewer, values, _ = await excluded_setup(db, external=True, child=child)
        values.update(external_employment=certificate_window(contract.id, case),
                      request_key='SYNTHETIC-external-disjoint-' + case)
        evidence = await create_insurance_evidence(db, company_id=company.id,
            data=InsuranceEvidenceCreate(**values), created_by=user.id)
        await review_insurance_evidence(db, company_id=company.id, evidence_id=evidence.id,
            reviewed_by=reviewer.id, approved=True)
        await db.commit()
        args = dict(company_id=company.id, leave_request_id=leave.id,
                    insurance_evidence_id=evidence.id, calculated_by=user.id)
        if case == 'short_gap':
            with pytest.raises(PayrollSickLeaveDerivationError, match='own reference period'):
                await calculate_sick_from_history(db, **args)
            assert await db.scalar(select(func.count()).select_from(Sick).where(
                Sick.company_id == company.id, Sick.leave_request_id == leave.id)) == 0
            return
        row = await calculate_sick_from_history(db, **args)
        await db.commit()
        await db.refresh(row)
        assert row.daily_benefit_amount == 1000 and row.sick_pay_amount == 7000
        assert row.employer_amount == (0 if child else 5000)
        assert row.reference_period_start == date(2025, 9, 1) and row.reference_period_end == date(2026, 8, 31)
        external = row.insurance_assessment['external_employment']
        proof = external['monthly_basis'][0]['monthly_source_proof']
        month, = proof['actual_months']
        assert month['month'] == '2026-09-01' and D(month['observed_total']) == 7500
        assert month['observed'][0]['covered_through'] == '2026-09-27'
        assert proof['normative_allocation'] == 'PENDING_NORMATIVE_DECISION'
        assert (await calculate_sick_from_history(db, **args)).id == row.id
        await db.refresh(evidence)
        assert evidence.external_employment == external['packet']
        assert evidence.excluded_reference == row.insurance_assessment['excluded_reference']

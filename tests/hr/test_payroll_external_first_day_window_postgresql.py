"""Independent external windows on a local first-day case. Synthetic PostgreSQL data only."""
import os
from decimal import Decimal as D

import pytest
from sqlalchemy import select, func
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.employee import Employee
from app.models.payroll_sick_leave import PayrollSickLeaveCalculation as Sick
from app.schemas.payroll_insurance_evidence import InsuranceEvidenceCreate
from app.services.payroll_insurance_evidence_service import create_insurance_evidence, review_insurance_evidence
from app.services.payroll_sick_history_service import calculate_sick_from_history
from app.services.payroll_sick_leave_service import PayrollSickLeaveDerivationError
from test_employee_foundation import employee_engine
from test_payroll_external_first_day_window import certificate_window
from test_payroll_sick_first_day import setup_first_day

pytestmark = [pytest.mark.asyncio, pytest.mark.skipif(
    os.getenv('RUN_POSTGRES_E2E') != '1', reason='Disposable PostgreSQL required')]


@pytest.mark.parametrize('case,expected', [
    ('missing', None), ('truncated', None), ('cross_gap', None),
    ('one_completed', ['2026-08-01']), ('cross', ['2026-08-01', '2026-09-01']),
])
async def test_external_reference_checked_before_local_first_day_benefit(employee_engine, case, expected):
    async with AsyncSession(employee_engine, expire_on_commit=False) as db:
        company, user, contract, _, leave, old = await setup_first_day(db)
        contract.employment_kind = 'external_secondary'
        employee = await db.get(Employee, contract.employee_id)
        employee.tax_number = '1234567890'
        await db.flush()
        values = {name: getattr(old, name) for name in InsuranceEvidenceCreate.model_fields}
        values.update(external_employment=certificate_window(contract.id, case),
                      request_key='SYNTHETIC-independent-period-' + case)
        evidence = await create_insurance_evidence(db, company_id=company.id,
            data=InsuranceEvidenceCreate(**values), created_by=user.id)
        await review_insurance_evidence(db, company_id=company.id, evidence_id=evidence.id,
            reviewed_by=old.reviewed_by, approved=True)
        await db.commit()
        args = dict(company_id=company.id, leave_request_id=leave.id,
                    insurance_evidence_id=evidence.id, calculated_by=user.id)
        if expected is None:
            with pytest.raises(PayrollSickLeaveDerivationError, match='own reference period'):
                await calculate_sick_from_history(db, **args)
            assert await db.scalar(select(func.count()).select_from(Sick).where(
                Sick.company_id == company.id, Sick.leave_request_id == leave.id)) == 0
            return
        original = await calculate_sick_from_history(db, **args)
        await db.commit()
        assert original.sick_pay_amount == D('7000.00') and original.reference_period_start is None
        external = original.insurance_assessment['external_employment']
        proof = external['monthly_basis'][0]['monthly_source_proof']
        assert [row['month'] for row in proof['actual_months']] == expected
        assert proof['normative_allocation'] == 'PENDING_NORMATIVE_DECISION'
        assert (await calculate_sick_from_history(db, **args)).id == original.id
        await db.refresh(evidence)
        assert evidence.external_employment == external['packet']

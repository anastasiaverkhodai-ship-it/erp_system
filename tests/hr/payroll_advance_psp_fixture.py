"""Synthetic test application after an advance, before monthly tax assessment."""
from types import SimpleNamespace
from uuid import uuid4

import pytest

from app.models.user import User
from app.services.payroll_psp_monthly_service import calculation_psp_decision
from app.services.payroll_statutory_service import (
    PayrollStatutoryValidationError, calculate_payroll_statutory_result,
)
from test_payroll_psp_claims_postgresql import approve, doc, register_claim


async def require_native_application(db, identity, calculation):
    # The advance retains its profile evidence. It cannot grant an arbitrary
    # monthly deduction, even if a generic legacy rule would have done so.
    with pytest.raises(PayrollStatutoryValidationError,
                       match='NATIVE_PSP_CLAIM_REQUIRED_FOR_NEW_ENTITLEMENT'):
        await calculate_payroll_statutory_result(
            db, company_id=identity['company'], payroll_calculation_id=calculation.id,
            actor_user_id=identity['actor'],
        )
    assert await calculation_psp_decision(
        db, company_id=identity['company'], calculation_id=calculation.id
    ) == (None, None)
    reviewer = User(email=f'advance-psp-{uuid4().hex}@example.test',
                    password_hash='SYNTHETIC-ONLY', first_name='Synthetic',
                    last_name='Reviewer', is_active=True)
    db.add(reviewer)
    await db.flush()
    case = SimpleNamespace(
        company=SimpleNamespace(id=identity['company']),
        employee=SimpleNamespace(id=identity['employee']),
        creator=SimpleNamespace(id=identity['actor']), reviewer=reviewer,
    )
    assert reviewer.id != identity['actor']
    request = await register_claim(db, case, await doc(db, case))
    await approve(db, case, request)

"""Next additive lifecycle gate draft; never run against frozen initial PSP gate.

All statements/identities/bytes are SYNTHETIC. Requires the real future additive
migration; this fixture must never substitute weaker test-only SQL guards.
"""
import os
from datetime import date
from decimal import Decimal as D

import pytest
import pytest_asyncio
from sqlalchemy.ext.asyncio import AsyncSession

from test_employee_foundation import employee_engine
from test_payroll_psp_claims_postgresql import (
    psp_engine, setup_case, doc, claim_input, register_claim, approve, load, calculate,
)
from test_payroll_tax_policy_corrections_postgresql import tax_engine, _install_guard_migration
from app.services.payroll_psp_claim_service import create_psp_claim
from app.services.payroll_psp_resolver import PSPBlocked

pytestmark = [pytest.mark.asyncio, pytest.mark.skipif(
    os.getenv('RUN_POSTGRES_E2E') != '1', reason='Disposable PostgreSQL required')]


@pytest_asyncio.fixture
async def psp_lifecycle_engine(psp_engine):
    await _install_guard_migration(psp_engine, 'p13psprecalc261208_psp_recalculation.py')
    yield psp_engine


async def withdraw(db, case, application, original, *, grounds=None):
    data = claim_input(application, parent=original.id, kind='withdrawal', grounds=grounds)
    data.facts.employer_elected = False
    return await create_psp_claim(db, company_id=case.company.id, employee_id=case.employee.id,
                                 data=data, actor_id=case.creator.id)


async def test_prospective_signed_withdrawal_and_new_application_preserve_history(psp_lifecycle_engine):
    async with AsyncSession(psp_lifecycle_engine, expire_on_commit=False) as db:
        case = await setup_case(db)
        original = await register_claim(db, case, await doc(db, case))
        await approve(db, case, original)
        instruction = await doc(db, case, issued=date(2026, 9, 5), received=date(2026, 9, 5),
            valid_from=date(2026, 10, 1), content=b'SYNTHETIC signed withdrawal from October 2026')
        stopped = await withdraw(db, case, instruction, original)
        assert calculate(case, await load(db, case)).applied == D('1664')
        with pytest.raises(PSPBlocked, match='PENDING_PSP_FACTS'):
            await load(db, case, month=date(2026, 10, 1))
        await approve(db, case, stopped)
        await db.commit()
        assert calculate(case, await load(db, case)).applied == D('1664')
        assert calculate(case, await load(db, case, month=date(2026, 10, 1)),
                         month=date(2026, 10, 1)).applied == 0
        new_application = await doc(db, case, issued=date(2026, 11, 5), received=date(2026, 11, 5))
        renewed = await register_claim(db, case, new_application, parent=stopped.id, kind='change')
        await approve(db, case, renewed, month=date(2026, 11, 1))
        await db.commit()
        assert calculate(case, await load(db, case, month=date(2026, 11, 1)),
                         month=date(2026, 11, 1)).applied == D('1664')


@pytest.mark.parametrize('effective', [None, date(2026, 8, 1), date(2026, 10, 2)])
async def test_missing_retroactive_or_daily_withdrawal_month_cannot_be_approved(psp_lifecycle_engine, effective):
    async with AsyncSession(psp_lifecycle_engine, expire_on_commit=False) as db:
        case = await setup_case(db)
        original = await register_claim(db, case, await doc(db, case))
        await approve(db, case, original)
        instruction = await doc(db, case, issued=date(2026, 9, 5), received=date(2026, 9, 5), valid_from=effective)
        request = await withdraw(db, case, instruction, original)
        with pytest.raises(PSPBlocked, match='EXPLICIT_PROSPECTIVE_WITHDRAWAL_MONTH_REQUIRED'):
            await approve(db, case, request)


async def test_withdrawal_does_not_require_renewing_the_given_up_medical_entitlement(psp_lifecycle_engine):
    async with AsyncSession(psp_lifecycle_engine, expire_on_commit=False) as db:
        case = await setup_case(db)
        medical = await doc(db, case, kind='adult_disability_pension_certificate', valid_to=date(2026, 8, 31))
        grounds = [dict(category='disability_i_ii', status='group_ii', document_ids=[medical.id])]
        original = await register_claim(db, case, await doc(db, case), grounds=grounds)
        await approve(db, case, original, month=date(2026, 7, 1))
        instruction = await doc(db, case, issued=date(2026, 9, 5), received=date(2026, 9, 5),
                                valid_from=date(2026, 10, 1))
        stopped = await withdraw(db, case, instruction, original, grounds=grounds)
        await approve(db, case, stopped)
        await db.commit()
        assert calculate(case, await load(db, case, month=date(2026, 7, 1)),
                         month=date(2026, 7, 1)).applied == D('2496')
        assert calculate(case, await load(db, case, month=date(2026, 10, 1)),
                         month=date(2026, 10, 1)).applied == 0


async def test_new_application_and_new_status_proof_do_not_rewrite_old_loss(psp_lifecycle_engine):
    async with AsyncSession(psp_lifecycle_engine, expire_on_commit=False) as db:
        case = await setup_case(db)
        application = await doc(db, case)
        old_medical = await doc(db, case, kind='adult_disability_pension_certificate',
                                valid_to=date(2026, 9, 30))
        grounds = [dict(category='disability_i_ii', status='group_ii', document_ids=[old_medical.id])]
        original = await register_claim(db, case, application, grounds=grounds)
        await approve(db, case, original)
        loss_doc = await doc(db, case, issued=date(2026, 9, 20), received=date(2026, 9, 25))
        event = dict(kind='status_lost', category='disability_i_ii', occurred_on='2026-09-20',
                     subject_key='employee', document_ids=[loss_doc.id])
        loss = await register_claim(db, case, application, parent=original.id,
            kind='status_event', received=date(2026, 9, 25), grounds=grounds, events=[event])
        await approve(db, case, loss)
        new_application = await doc(db, case, issued=date(2026, 11, 5), received=date(2026, 11, 5))
        new_medical = await doc(db, case, kind='adult_disability_pension_certificate',
            issued=date(2026, 11, 1), received=date(2026, 11, 5), valid_from=date(2026, 11, 1),
            valid_to=date(2027, 10, 31))
        regained = await register_claim(db, case, new_application, parent=loss.id, kind='change',
            grounds=[dict(category='disability_i_ii', status='group_ii', began_on='2026-11-01',
                          document_ids=[new_medical.id])], events=[event])
        await approve(db, case, regained, month=date(2026, 11, 1))
        await db.commit()
        assert calculate(case, await load(db, case, month=date(2026, 10, 1)),
                         month=date(2026, 10, 1)).applied == 0
        assert calculate(case, await load(db, case, month=date(2026, 11, 1)),
                         month=date(2026, 11, 1)).applied == D('2496')

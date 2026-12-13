"""One real reference per synthetic receipt, even across differently encoded files."""
import os
from types import SimpleNamespace

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.employee import Employee
from app.models.payroll_psp_recovery import PayrollPSPRecoveryEvidence as Evidence
from app.services.payroll_psp_recovery_plan import RecoveryError
from test_payroll_psp_personal_reconciliation_postgresql import (
    employee_engine, tax_engine, psp_engine, classification_engine, minimum_month_engine,
    recovery_engine, batch_engine, advance_engine, annual_engine,
    JAN, NEXT, REF, BANK, seed_recovery, declaration, submit, receipt, remit, snapshot, view,
)

pytestmark = [pytest.mark.asyncio, pytest.mark.skipif(
    os.getenv('RUN_POSTGRES_E2E') != '1', reason='Disposable PostgreSQL required')]


async def test_receipt_collision_cannot_reduce_remainder_or_rewrite_source(annual_engine):
    async with AsyncSession(annual_engine, expire_on_commit=False) as db:
        c = await seed_recovery(db, violation=True)
        await submit(db, c, await declaration(db, c))
        raw = 'SYNTHETIC personal 12\u200b001'
        first = await receipt(db, c, '100', ref=raw)
        await db.commit()
        before = await snapshot(db, c.company.id)
        original = await view(db, c)
        assert original['personal_receipts'] == dict(principal='100', penalty='0')
        assert original['undocumented_remainder'] == dict(principal='199.52', penalty='299.52')
        for ref, reason in [
            ('SYNTHETIC personal 12001', 'Duplicate'),
            ('synthetic PERSONAL １２\u2060００１', 'Duplicate'),
            ('\u200b\ufeff\u2060\u200d' * 3, 'actual payment reference'),
            (REF.replace('accepted', 'acc\u200bepted'), 'declaration number'),
        ]:
            with pytest.raises(RecoveryError, match=reason):
                async with db.begin_nested():
                    other = await receipt(db, c, '100', ref=ref, received=NEXT)
                    assert first.document_id != other.document_id
                    assert await view(db, c, JAN) == original
                    await view(db, c, NEXT)
            assert await view(db, c) == original
            assert await snapshot(db, c.company.id) == before

        # Exact identity of the accepted declaration remains mandatory.
        with pytest.raises(RecoveryError, match='active declaration'):
            async with db.begin_nested():
                await receipt(db, c, '100', ref='SYNTHETIC personal 12002',
                              declaration_ref=REF.replace('accepted', 'acc\u200bepted'))
                await view(db, c)

        second = await receipt(db, c, '100', ref='SYNTHETIC personal 12002', received=NEXT)
        await db.commit()
        assert await view(db, c, JAN) == original
        inspected = await view(db, c, NEXT)
        assert inspected['personal_receipts'] == dict(principal='200', penalty='0')
        assert inspected['undocumented_remainder'] == dict(principal='99.52', penalty='299.52')
        assert [x['evidence_id'] for x in inspected['receipts']] == [first.id, second.id]
        assert inspected['ledger_outstanding'] == original['ledger_outstanding']
        assert inspected['financial_application'] == 'BLOCKED' and not inspected['employer_bank_posting']
    async with AsyncSession(annual_engine, expire_on_commit=False) as db:
        assert await view(db, c, NEXT) == inspected
        assert await snapshot(db, c.company.id) == before
        saved = await db.scalar(select(Evidence.facts).where(
            Evidence.company_id == c.company.id, Evidence.id == first.id))
        assert saved['actual_budget_payment_reference'] == raw


async def test_employer_reference_and_unrelated_pending_proof_are_distinct(annual_engine):
    async with AsyncSession(annual_engine, expire_on_commit=False) as db:
        c = await seed_recovery(db, violation=True)
        await remit(db, c, '420.48')
        await submit(db, c, await declaration(db, c))
        await receipt(db, c, '100')
        await db.commit()
        before = await snapshot(db, c.company.id)
        original = await view(db, c)
        for ref in (BANK.replace('6001', '60\u200b01'), 'SYNTHETIC employer trans\ufefffer document'):
            with pytest.raises(RecoveryError, match='company remittance'):
                async with db.begin_nested():
                    await receipt(db, c, '100', ref=ref)
                    await view(db, c)
            assert await view(db, c) == original

        # A document for another employee is independently registered before
        # attribution. Its empty comparison key cannot invalidate this case.
        employee = Employee(company_id=c.company.id, employee_number='SYNTHETIC-OTHER',
                            first_name='Synthetic', last_name='Other', hire_date=c.employee.hire_date,
                            created_by=c.creator.id)
        db.add(employee)
        await db.flush()
        other = SimpleNamespace(company=c.company, employee=employee, creator=c.creator,
                                reviewer=c.reviewer, case=SimpleNamespace(id=c.case.id + 1))
        await receipt(db, other, '10', ref='\u200b' * 10, declaration_ref='SYNTHETIC separate declaration')
        await db.commit()
        assert await view(db, c) == original
        assert await snapshot(db, c.company.id) == before

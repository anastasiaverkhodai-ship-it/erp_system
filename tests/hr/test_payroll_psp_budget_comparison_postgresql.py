"""Private transcriptions and isolated PostgreSQL with synthetic employee records."""
from copy import deepcopy
from decimal import Decimal as D
import os

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from app.schemas.payroll_psp_budget_comparison import BudgetComparison
from app.services.payroll_psp_budget_comparison import compare_budget_credits
from app.services.payroll_psp_recovery_plan import RecoveryError
from app.services.payroll_tax_policy_correction_source import source_hash
from test_payroll_psp_claims_postgresql import doc
from test_payroll_psp_personal_reconciliation_postgresql import (
    employee_engine, tax_engine, psp_engine, classification_engine, minimum_month_engine,
    recovery_engine, batch_engine, advance_engine, annual_engine,
    JAN, NEXT, LATER, REF, collect, seed_final, seed_recovery, declaration, submit, receipt, remit,
    snapshot, view, evidence,
)

pytestmark = [pytest.mark.asyncio, pytest.mark.skipif(
    os.getenv('RUN_POSTGRES_E2E') != '1', reason='Disposable PostgreSQL required')]


async def _proof(db, c, **options):
    return await doc(db, c, kind='psp_personal_repayment', issued=NEXT,
                     content=b'SYNTHETIC credit statement. No actual issuer approval.', **options)


def _line(c, item, proof, shares, operation='SYNTHETIC 111'):
    return dict(evidence_id=item.id, document_id=proof.id, document_sha256=proof.content_sha256,
                taxpayer_identity=c.employee.tax_number, declaration_reference=REF,
                payment_reference=item.facts['actual_budget_payment_reference'], operation_reference=operation,
                credit_year=2027, credited_on=NEXT.isoformat(), operation='credit',
                principal=item.facts['principal'], penalty=item.facts['penalty'],
                shares=[dict(revision_id=rid, principal=amount) for rid, amount in shares])


async def _compare(db, c, report, *lines, as_of=NEXT):
    data = BudgetComparison.model_validate(dict(reconciliation_sha256=report['reconciliation_sha256'],
                                                credits=list(lines)))
    return await compare_budget_credits(db, company_id=c.company.id, case_id=c.case.id, as_of=as_of, data=data)


async def test_two_period_partial_allocation_uses_actual_revision_and_taxpayer(annual_engine):
    async with AsyncSession(annual_engine, expire_on_commit=False) as db:
        c = await seed_final(db)
        await submit(db, c, await declaration(db, c))
        item = await receipt(db, c, '100')
        proof = await _proof(db, c, received=NEXT)
        await db.commit()
        original = await snapshot(db, c.company.id)
        report = await view(db, c, NEXT)
        assert report['principal_attribution'] == 'PER_REVISION_ALLOCATION_REQUIRED'
        small, large = sorted(report['pit_sources'], key=lambda x: D(x['delta']))
        a, b = small['revision_id'], large['revision_id']
        line = _line(c, item, proof, [(a, '18'), (b, '82')])
        result = await _compare(db, c, report, line)
        assert {r['revision_id']: r['principal'] for r in result['by_revision']} == {a:'18', b:'82'}
        assert result['undocumented_remainder'] == dict(principal='217.52', penalty='0')
        assert result['ledger_outstanding'] == dict(principal='317.52', penalty='0')
        assert result['status'] == 'MATCHED_PENDING_REVIEW' and result['budget_allocation'] == 'UNVERIFIED'
        assert result['financial_application'] == 'BLOCKED' and not result['employer_bank_posting']
        assert 'SYNTHETIC' not in str(result) and c.employee.tax_number not in str(result)
        assert result['comparison_sha256'] == source_hash({k:v for k,v in result.items() if k != 'comparison_sha256'})
        with pytest.raises(RecoveryError, match='scope'):
            await _compare(db, c, dict(report, reconciliation_sha256='0'*64), line)
        for changes, match in [
            (dict(credit_year=2026), 'dates'), (dict(credited_on='2027-01-20'), 'dates'),
            (dict(document_sha256='1'*64), 'dates'), (dict(taxpayer_identity='OTHER'), 'identity'),
            (dict(payment_reference='OTHER'), 'identity'), (dict(declaration_reference='OTHER'), 'identity'),
            (dict(document_id=item.document_id), 'Separate'),
            (dict(principal='99', penalty='1'), 'principal and penalty'),
            (dict(shares=[dict(revision_id=a, principal='100')]), 'exceeds'),
            (dict(shares=[dict(revision_id=b, principal='99.99')]), 'reconciled'),
            (dict(shares=[dict(revision_id=2147483647, principal='100')]), 'this case'),
        ]:
            with pytest.raises(RecoveryError, match=match):
                await _compare(db, c, report, dict(line, **changes))
        assert await _compare(db, c, report, line) == result
        assert await snapshot(db, c.company.id) == original
    async with AsyncSession(annual_engine, expire_on_commit=False) as db:
        assert await _compare(db, c, report, line) == result
        assert await view(db, c, NEXT) == report


async def test_earlier_salary_collection_partial_penalty_and_later_budget_record(annual_engine):
    async with AsyncSession(annual_engine, expire_on_commit=False) as db:
        c = await seed_recovery(db, violation=True)
        await collect(db, c, '100', '40')
        await db.commit()
        await remit(db, c, '520.48')
        statement = await evidence(db, c, 'annual_declaration', issued=JAN, received=JAN, facts=dict(
            case_id=c.case.id, tax_year=2026, principal='199.52', penalty='259.52', declaration_reference=REF,
            statement_received_on=JAN, termination_contract_id=None))
        await submit(db, c, statement)
        first = await receipt(db, c, '0', '50')
        second = await receipt(db, c, '199.52', '209.52', ref='SYNTHETIC personal 12002', paid=NEXT)
        proof = await _proof(db, c, received=LATER)
        await db.commit()
        original = await snapshot(db, c.company.id)
        earlier = await view(db, c, NEXT)
        source, = earlier['pit_sources']
        a = _line(c, first, proof, [])
        b = _line(c, second, proof, [(source['revision_id'], '199.52')], operation='SYNTHETIC 112')
        with pytest.raises(RecoveryError, match='dates'):
            await _compare(db, c, earlier, a, b)
        report = await view(db, c, LATER)
        with pytest.raises(RecoveryError, match='Each retained receipt'):
            await _compare(db, c, report, b, as_of=LATER)
        with pytest.raises(RecoveryError, match='repeated budget'):
            await _compare(db, c, report, a, dict(b, operation_reference='synthetic 1\u200b11'), as_of=LATER)
        lines = deepcopy([a, b])
        result = await _compare(db, c, report, a, b, as_of=LATER)
        assert lines == [a, b]
        assert result['documented'] == result['ledger_outstanding'] == dict(principal='199.52', penalty='259.52')
        assert result['undocumented_remainder'] == dict(principal='0', penalty='0')
        assert result['by_revision'][0]['employer_ledger_outstanding'] == '199.52'
        assert result['financial_application'] == 'BLOCKED' and not result['restores_psp']
        assert await snapshot(db, c.company.id) == original

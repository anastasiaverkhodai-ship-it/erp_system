"""SYNTHETIC isolated PostgreSQL. All documents and collection limits are test data."""
import os
from copy import deepcopy
from datetime import timedelta
from decimal import Decimal as D
from unittest.mock import patch

import pytest
import pytest_asyncio
from alembic import op
from sqlalchemy import select, text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from test_employee_foundation import employee_engine
from test_payroll_tax_policy_corrections_postgresql import tax_engine, _install_guard_migration, _rows
from test_payroll_psp_claims_postgresql import psp_engine
from test_payroll_income_classification_postgresql import classification_engine, minimum_month_engine
from test_payroll_psp_recovery_postgresql import recovery_engine, evidence
from test_payroll_psp_recovery_paid_postgresql import paid
from test_payroll_employment_expansion_postgresql import expanded_case, command, CORRECTION, END, HISTORY
from app.models.account import Account
from app.models.bank_account import BankAccount
from app.models.payroll_paid_income import PayrollPaidIncome
from app.models.journal_entry import JournalEntry
from app.models.payroll_employment_expansion import (
    PayrollEmploymentExpansionRequest as Request, PayrollEmploymentExpansionReview as Review,
)
from app.models.payroll_sick_correction_application import (
    PayrollSickCorrectionApplication as Application, PayrollSickPayrollRevision as Revision,
)
from app.models.payroll_psp_recovery import (
    PayrollPSPRecoveryCase as Case, PayrollPSPRecoveryReview as RecoveryReview,
    PayrollPSPRecoveryEvent as Event,
)
from app.schemas.payroll_employment_expansion import EmploymentExpansionCreate
from app.schemas.payroll_psp_recovery import RecoveryCollectionCreate
from app.services.payroll_employment_expansion_service import request_employment_expansion, apply_employment_expansion
from app.services.payroll_psp_recovery_service import recovery_position
from app.services.payroll_psp_recovery_collection import collect_recovery_from_salary
from app.services.payroll_psp_recovery_guards import require_recovery_settlement
from app.services.payroll_psp_recovery_plan import RecoveryError
from app.services.payroll_tax_policy_correction_source import source_hash

pytestmark = [pytest.mark.asyncio, pytest.mark.skipif(
    os.getenv('RUN_POSTGRES_E2E') != '1', reason='Disposable PostgreSQL required')]
MIGRATION = 'p13emprec261208_employment_psp_recovery.py'
ALL = HISTORY + (Application, Revision, Request, Review, Case, RecoveryReview, Event, JournalEntry, PayrollPaidIncome)


@pytest_asyncio.fixture
async def employment_recovery_engine(recovery_engine):
    # Both tables are metadata-owned in this fixture. Install the entire SQL
    # guard chain and exercise both newer migrations without any omissions.
    execute = op.execute

    def isolated(statement, *args, **kwargs):
        sql = str(statement).strip()
        if sql.startswith(('CREATE TABLE payroll_employment_expansion_requests',
                           'CREATE TABLE payroll_employment_expansion_reviews')):
            return None
        if sql.startswith('DO $$ BEGIN IF EXISTS') and 'GRANT SELECT,INSERT ON payroll_employment_expansion_requests' in sql:
            return None
        return execute(statement, *args, **kwargs)

    with patch.object(op, 'execute', isolated):
        await _install_guard_migration(recovery_engine, 'p13empmonth261208_reviewed_employment_month_expansion.py')
    await _install_guard_migration(recovery_engine, 'p13recbatch261212_reviewed_batch_collection.py')
    await _install_guard_migration(recovery_engine, MIGRATION)
    yield recovery_engine


async def prepare(db, *, salary=11000, defect=None, percentage='20'):
    c = await expanded_case(db, salary=salary)
    c.company.edrpou = '12345678'
    account = Account(company_id=c.company.id, code='377PSP', name='SYNTHETIC employee receivable',
                      account_type='asset', normal_balance='debit', is_active=True,
                      is_postable=True, is_system=False)
    db.add(account)
    await db.flush()
    late = CORRECTION + timedelta(days=1)
    actual = await evidence(db, c, 'actual_withholding',
        received=late if defect == 'late' else END,
        facts=dict(payroll_period_id=c.period.id + int(defect == 'period'),
            original_calculation_ids=[c.calculations[0].id + int(defect == 'membership')],
            actual_pit_withheld='60.47' if defect == 'amount' else '60.48',
            withholding_date=END, issuer_employer_key='UA:87654321' if defect == 'issuer' else 'UA:12345678',
            source_transaction_references=['SYNTHETIC actual prior withholding statement']))
    c.authority = await evidence(db, c, 'collection_authority', facts=dict(
        applicable_from=late if defect == 'future' else END,
        applicable_to=END if defect == 'expired' else None,
        legal_basis_reference='SYNTHETIC reviewed collection limit', maximum_percentage=percentage,
        aggregate_includes_other_deductions=True, taxable_post_tax_income_only=True,
        employee_receivable_account_id=account.id, penalty_liability_account_id=None,
        accounting_basis_reference='SYNTHETIC reviewed employee receivable recognition policy',
        collection_base_mode='remaining_taxable_post_tax_income'))
    actual_id, authority_id = actual.id, c.authority.id
    if defect == 'kind':
        actual_id, authority_id = authority_id, actual_id
    if defect == 'absent':
        actual_id = max(actual_id, authority_id) + 1
    c.command = EmploymentExpansionCreate.model_validate(command(c).model_dump(mode='json') | {
        'recovery_basis': dict(actual_withholding_evidence_ids=[actual_id], authority_evidence_id=authority_id)})
    await db.commit()
    return c


async def submit(db, c):
    request = await request_employment_expansion(db, company_id=c.company.id, data=c.command, actor_id=c.creator.id)
    await db.commit()
    return request


async def apply(db, c, req):
    return await apply_employment_expansion(db, company_id=c.company.id, request_id=req.id, actor_id=c.reviewer.id)


async def collect(db, c, case, fresh):
    bank = await db.scalar(select(BankAccount).where(BankAccount.company_id == c.company.id))
    return await collect_recovery_from_salary(db, company_id=c.company.id, case_id=case.id,
        data=RecoveryCollectionCreate(income_calculation_id=fresh, collection_date=CORRECTION,
            principal=D('299.52'), penalty=D('0'), authority_evidence_id=c.authority.id,
            bank_account_id=bank.id, request_key='SYNTHETIC-EMPLOYMENT-COLLECTION'),
        actor_id=c.reviewer.id)


@pytest.mark.parametrize('percentage', ['20', '5'])
async def test_old_debt_separate_from_fresh_tax_and_paid_income(employment_recovery_engine, percentage):
    async with AsyncSession(employment_recovery_engine, expire_on_commit=False) as db:
        c = await prepare(db, percentage=percentage)
        company = c.company.id
        history = HISTORY + (PayrollPaidIncome,)
        before = await _rows(db, company, history)
        req = await submit(db, c)
        assert req.source_snapshot['schema'] == 'payroll-employment-expansion-source-v2'
        assert (await submit(db, c)).id == req.id
        with pytest.raises(ValueError, match='Independent employment'):
            await apply_employment_expansion(db, company_id=company, request_id=req.id, actor_id=c.creator.id)
        application = await apply(db, c, req)
        await db.commit()
        assert (await apply(db, c, req)).id == application.id
        review = await db.scalar(select(Review).where(Review.company_id == company, Review.request_id == req.id))
        fresh = review.output_members['fresh'][0]['payroll_calculation_id']
        case = (await db.scalars(select(Case).where(Case.company_id == company))).one()
        _, approval, debt, events, state = await recovery_position(
            db, company_id=company, case_id=case.id, as_of=CORRECTION)
        assert case.created_by == req.created_by == c.creator.id
        assert approval.reviewed_by == review.reviewed_by == c.reviewer.id
        assert approval.creation_xid == review.creation_xid
        assert (await db.get(JournalEntry, approval.recognition_journal_id)).status == 'posted'
        assert not events and state.principal_outstanding == debt.principal == D('299.52')
        assert debt.penalty == 0
        member, = case.source_snapshot['members']
        revision, = member['revisions']
        assert member['request']['id'] == req.id and member['review']['application_id'] == application.id
        assert revision['original_calculation_id'] == c.calculations[0].id
        assert revision['replacement_calculation_id'] != fresh
        assert D(revision['original_financial']['personal_income_tax']) == D('60.48')
        assert D(revision['replacement_financial']['personal_income_tax']) == D('360.00')
        with pytest.raises(RecoveryError, match='Outstanding PSP'):
            await require_recovery_settlement(db, company_id=company, employee_id=c.employee.id,
                                               payment_date=CORRECTION, error_type=RecoveryError)
        if percentage == '5':
            checkpoint = await _rows(db, company, ALL)
            with pytest.raises(RecoveryError, match='ceiling'):
                await collect(db, c, case, fresh)
            assert checkpoint == await _rows(db, company, ALL)
        else:
            event = await collect(db, c, case, fresh)
            await db.commit()
            assert (await collect(db, c, case, fresh)).id == event.id
            body = await paid(db, event)
            assert body['schema'] == 'PAYROLL_PAID_INCOME_V2'
            assert body['allocation'] == dict(gross='4000.00', pit='720.00', levy='200.00', net='3080.00')
            assert body['cash'] == '2780.48'
            assert body['recovery_paid_source']['debt_target']['same_income'] is False
            assert body['recovery_event_source_sha256'] == event.source_sha256
            state = (await recovery_position(db, company_id=company, case_id=case.id, as_of=CORRECTION))[-1]
            assert state.fully_repaid_on == CORRECTION and state.principal_outstanding == 0
            await require_recovery_settlement(db, company_id=company, employee_id=c.employee.id,
                                              payment_date=CORRECTION, error_type=RecoveryError)
        after = await _rows(db, company, history)
        assert all(all(row in after[table] for row in rows) for table, rows in before.items())


@pytest.mark.parametrize('defect,expected', [
    ('amount', 'Actual withholding'), ('issuer', 'Actual withholding'), ('period', 'Actual withholding'),
    ('membership', 'Actual withholding'), ('late', 'Actual withholding'),
    ('future', 'Collection authority'), ('expired', 'Collection authority'),
    ('kind', 'evidence missing'), ('absent', 'evidence missing'),
])
async def test_missing_or_unrelated_document_never_authorizes_request(employment_recovery_engine, defect, expected):
    async with AsyncSession(employment_recovery_engine, expire_on_commit=False) as db:
        c = await prepare(db, defect=defect)
        before = await _rows(db, c.company.id, ALL)
        with pytest.raises(RecoveryError, match=expected):
            await submit(db, c)
        assert before == await _rows(db, c.company.id, ALL)


async def test_zero_debt_with_documents_rolls_back_every_new_row(employment_recovery_engine):
    async with AsyncSession(employment_recovery_engine, expire_on_commit=False) as db:
        c = await prepare(db, salary=2200)
        req = await submit(db, c)
        before = await _rows(db, c.company.id, ALL)
        with pytest.raises(RecoveryError, match='No positive net underpayment'):
            await apply(db, c, req)
        assert before == await _rows(db, c.company.id, ALL)


async def test_sql_rejects_rehashed_document_substitution(employment_recovery_engine):
    async with AsyncSession(employment_recovery_engine, expire_on_commit=False) as db:
        c = await prepare(db)
        req = await submit(db, c)
        company = c.company.id
        before = await _rows(db, company, ALL)
        source = deepcopy(req.source_snapshot)
        source['recovery_basis']['actual_withholding']['source_sha256'] = '0' * 64
        payload = req.payload | {'request_key': 'SYNTHETIC-REHASHED'}
        with pytest.raises(DBAPIError, match='documentary source mismatch'):
            async with db.begin_nested():
                db.add(Request(company_id=company, employee_id=req.employee_id, payroll_period_id=req.payroll_period_id,
                    calculation_id=req.calculation_id, request_key=payload['request_key'], fingerprint=source_hash(payload),
                    payload=payload, source_snapshot=source, source_sha256=source_hash(source), created_by=req.created_by))
                await db.flush()
                await db.execute(text('SET CONSTRAINTS ALL IMMEDIATE'))
        assert before == await _rows(db, company, ALL)


async def test_sql_requires_atomic_independent_debt_journal(employment_recovery_engine, monkeypatch):
    from app.services import payroll_employment_recovery as adapter

    async def skip_recognition(*args, **kwargs):
        return None

    async with AsyncSession(employment_recovery_engine, expire_on_commit=False) as db:
        c = await prepare(db)
        req = await submit(db, c)
        company = c.company.id
        before = await _rows(db, company, ALL)
        monkeypatch.setattr(adapter, 'recognize_debt', skip_recognition)
        with pytest.raises(DBAPIError, match='matching independent recovery'):
            async with db.begin_nested():
                await apply(db, c, req)
                await db.execute(text('SET CONSTRAINTS ALL IMMEDIATE'))
        assert before == await _rows(db, company, ALL)

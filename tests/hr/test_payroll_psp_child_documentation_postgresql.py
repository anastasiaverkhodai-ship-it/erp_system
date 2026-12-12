"""Synthetic child PSP facts, reviewer separation, SQL parity and history protection."""
from copy import deepcopy
from dataclasses import asdict
from datetime import date
from decimal import Decimal as D
import json
import os

import pytest
import pytest_asyncio
from sqlalchemy import select, text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from test_employee_foundation import employee_engine
from test_payroll_tax_policy_corrections_postgresql import tax_engine, _install_guard_migration, _migration
from test_payroll_psp_claims_postgresql import (
    psp_engine, setup_case, doc, register_claim, approve, load, calculate, MONTH,
)
from test_payroll_psp_lifecycle_postgresql import psp_lifecycle_engine
from test_payroll_psp_monthly_postgresql import seed_month, assess
from test_payroll_psp_cutover_migration_postgresql import _change
from app.models.payroll import PayrollCalculationLine
from app.models.payroll_psp import PayrollPSPClaimReview as Review, PayrollPSPMonthlyDecision as Decision
from app.models.payroll_statutory import PayrollStatutoryResultLine as TaxLine
from app.schemas.payroll_psp import PSPDocumentCreate
from app.services.payroll_psp_claim_service import register_psp_document
from app.services.payroll_psp_proof import canonical, digest
from app.services.payroll_psp_resolver import DocumentKind as K, PSPBlocked
from app.services.payroll_tax_policy_correction_source import snapshot_row, source_hash

pytestmark = [pytest.mark.asyncio, pytest.mark.skipif(
    os.getenv('RUN_POSTGRES_E2E') != '1', reason='Disposable PostgreSQL required')]
MIGRATION = 'p13pspmed261212_psp_child_documentation.py'
BIRTHDAY = date(2026, 9, 16)
EVENT = date(2026, 9, 30)
RECEIPT = date(2026, 10, 5)
KEY = 'synthetic-child'


@pytest_asyncio.fixture
async def child_engine(psp_lifecycle_engine):
    await _install_guard_migration(psp_lifecycle_engine, MIGRATION)
    yield psp_lifecycle_engine


def member(key, birth, *other, disabled=False, born='2016-01-03'):
    return dict(key=key, born_on=born, relationship='parent',
                was_maintained_in_eligible_period=True, disabled_during_eligible_period=disabled,
                document_ids=[birth.id, *(item.id for item in other)])


async def transition(db, case, variant='complete'):
    birth = await doc(db, case, kind=K.BIRTH_OR_PARENTAGE.value, subject=KEY)
    early = await doc(db, case, kind=K.CHILD_MEDICAL.value, subject=KEY,
                      valid_from=date(2026, 1, 3), valid_to=date(2026, 9, 15) if variant == 'gap' else BIRTHDAY)
    receipt = date(2026, 9, 17) if variant == 'late' else BIRTHDAY
    late = await doc(db, case, kind=K.CHILD_PENSION.value, subject=KEY, issued=BIRTHDAY,
                     received=receipt, valid_from=BIRTHDAY, valid_to=None if variant == 'unknown' else EVENT)
    application = await doc(db, case, issued=receipt, received=receipt)
    proofs = [early, late] if variant != 'one' else [late]
    person = member(KEY, birth, *proofs, disabled=True, born='2010-09-16')
    return await register_claim(db, case, application, grounds=[dict(category='disabled_child')],
                                children=[person])


async def protect_history(db):
    # Alembic executes directly on the connection. Create its savepoint
    # here so the rejected downgrade rolls back before the next ORM query.
    connection = await db.connection()
    with pytest.raises(DBAPIError, match='Cannot remove retained PSP child evidence history'):
        async with connection.begin_nested():
            await _change(connection, _migration(MIGRATION).downgrade)


async def test_two_proofs_yield_one_monthly_tax_benefit_across_contracts(child_engine):
    async with AsyncSession(child_engine, expire_on_commit=False) as db:
        case = await seed_month(db, peers=True, claim=False)
        request = await transition(db, case)
        ids = request.payload['data']['facts']['children'][0]['document_ids']
        with pytest.raises(PSPBlocked, match='INDEPENDENT_CLAIM_REVIEWER'):
            await approve(db, case, request, actor=case.creator.id)
        await approve(db, case, request)
        await db.commit()
        salary = select(PayrollCalculationLine).where(
            PayrollCalculationLine.company_id == case.company.id).order_by(PayrollCalculationLine.id)
        before = [snapshot_row(row) for row in (await db.scalars(salary)).all()]
        for calc in reversed(case.calculations):
            await assess(db, case, calc)
            await db.commit()
        decision = (await db.scalars(select(Decision).where(Decision.company_id == case.company.id))).one()
        entitlement = decision.decision['entitlement']
        assert D(entitlement['eligible_wage']) == D('4000')
        assert D(entitlement['applied']) == D('2496')
        assert entitlement['candidates'][0]['document_ids'] == sorted(map(str, ids))
        assert decision.decision_sha256 == source_hash(decision.decision)
        pit = (await db.scalars(select(TaxLine).where(
            TaxLine.company_id == case.company.id, TaxLine.component == 'personal_income_tax'))).all()
        assert {line.source_psp_decision_id for line in pit} == {decision.id}
        assert sum(line.benefit_amount_applied for line in pit) == D('2496')
        assert sum(line.amount for line in pit) == D('270.72')
        await protect_history(db)
        assert before == [snapshot_row(row) for row in (await db.scalars(
            salary.execution_options(populate_existing=True))).all()]


@pytest.mark.parametrize('variant', ['one', 'gap', 'late', 'unknown'])
async def test_unilateral_or_incomplete_transition_fails_in_service_and_sql(child_engine, variant):
    async with AsyncSession(child_engine, expire_on_commit=False) as db:
        case = await setup_case(db)
        request = await transition(db, case, variant)
        with pytest.raises(PSPBlocked, match='UNVERIFIED_CHILD_MEDICAL_TRANSITION_MONTH'):
            await approve(db, case, request)
        facts = request.payload['data']['facts']
        with pytest.raises(DBAPIError, match='Unverified midmonth child medical transition'):
            async with db.begin_nested():
                await db.scalar(text('''SELECT erp_psp_ground(:co,:emp,CAST(:facts AS jsonb),
                    CAST(:ground AS jsonb),:month,4000)'''), dict(
                    co=case.company.id, emp=case.employee.id, facts=json.dumps(facts),
                    ground=json.dumps(facts['grounds'][0]), month=MONTH))
        assert await db.scalar(select(Review.id).where(Review.claim_id == request.id)) is None


async def family(db, case):
    application = await doc(db, case)
    first = await doc(db, case, kind=K.BIRTH_OR_PARENTAGE.value, subject=KEY)
    second = await doc(db, case, kind=K.BIRTH_OR_PARENTAGE.value, subject='sibling')
    children = [member(KEY, first), member('sibling', second)]
    grounds = [dict(category='children_two_plus')]
    request = await register_claim(db, case, application, children=children, grounds=grounds)
    await approve(db, case, request, month=date(2026, 8, 1))
    return application, request, dict(
        parent=request.id, kind='status_event', received=RECEIPT, children=children, grounds=grounds)


async def event_proof(db, case, *, number='SYNTHETIC-EVENT-NUMBER', effective=EVENT):
    data = PSPDocumentCreate(
        request_key='SYNTHETIC-CHILD-EVENT', document_kind=K.CHILD_RELINQUISHMENT,
        subject_key=KEY, issued_on=date(2026, 10, 4), received_on=RECEIPT,
        valid_from=effective, document_number=number, internal_registration_id='SYNTHETIC-EVENT',
        source_kind='paper_archive', archive_reference='SYNTHETIC-ARCHIVE-ONLY')
    return await register_psp_document(db, company_id=case.company.id, employee_id=case.employee.id,
                                       data=data, actor_id=case.creator.id)


def event(evidence):
    return dict(kind='child_relinquished', occurred_on=EVENT, subject_key=KEY, document_ids=[evidence.id])


async def test_late_independently_reviewed_event_affects_september_not_august(child_engine):
    async with AsyncSession(child_engine, expire_on_commit=False) as db:
        case = await setup_case(db)
        application, original, changes = await family(db, case)
        assert calculate(case, await load(db, case)).applied == D('3328')
        evidence = await event_proof(db, case)
        request = await register_claim(db, case, application, events=[event(evidence)], **changes)
        with pytest.raises(PSPBlocked, match='PENDING_PSP_FACTS'):
            await load(db, case)
        await approve(db, case, request, month=date(2026, 10, 1))
        await db.commit()
        for month, expected in [(date(2026, 8, 1), D('3328')), (MONTH, D('0')), (date(2026, 10, 1), D('0'))]:
            result = calculate(case, await load(db, case, month=month), month=month)
            assert result.applied == expected
            params = dict(co=case.company.id, emp=case.employee.id, month=month,
                          facts=json.dumps(request.payload['data']['facts']),
                          ids=json.dumps(list(result.income_source_ids)), pure=json.dumps(canonical(asdict(result))))
            assert await db.scalar(text('''SELECT erp_psp_entitlement(:co,:emp,CAST(:facts AS jsonb),:month,4000,
                  CAST(:ids AS jsonb))=erp_psp_numeric_entitlement(CAST(:pure AS jsonb))'''), params)
        await protect_history(db)
        assert original.payload['data']['facts']['events'] == []


@pytest.mark.parametrize('variant', ['date', 'number', 'employee', 'guardian', 'generic', 'category'])
async def test_child_relinquishment_rejects_relabelled_or_insufficient_proof(child_engine, variant):
    async with AsyncSession(child_engine, expire_on_commit=False) as db:
        case = await setup_case(db)
        application, original, changes = await family(db, case)
        if variant == 'generic':
            evidence = await doc(db, case, kind=K.BIRTH_OR_PARENTAGE.value, subject=KEY,
                                 issued=RECEIPT, received=RECEIPT, valid_from=EVENT)
        else:
            evidence = await event_proof(db, case, number=None if variant == 'number' else 'SYNTHETIC-EVENT',
                                         effective=MONTH if variant == 'date' else EVENT)
        fact = event(evidence)
        if variant == 'employee':
            fact['subject_key'] = 'employee'
        elif variant == 'guardian':
            changes['children'][0]['relationship'] = 'guardian'
        elif variant == 'category':
            fact['category'] = 'children_two_plus'
        with pytest.raises(PSPBlocked, match='CHILD_RELINQUISHMENT_REQUIRES'):
            await register_claim(db, case, application, events=[fact], **changes)
        row = deepcopy(snapshot_row(original))
        row['received_on'] = RECEIPT
        row['event_kind'] = 'status_event'
        row['payload']['data']['facts'].update(children=changes['children'], events=[dict(category=None) | fact])
        row['fingerprint'] = digest(row['payload'])
        with pytest.raises(DBAPIError, match='Child relinquishment requires|PSP document subject'):
            async with db.begin_nested():
                await db.execute(text('''SELECT erp_psp_facts_check(
                    jsonb_populate_record(NULL::payroll_psp_claims,CAST(:row AS jsonb)))'''),
                    {'row': json.dumps(canonical(row))})
        assert calculate(case, await load(db, case)).applied == D('3328')

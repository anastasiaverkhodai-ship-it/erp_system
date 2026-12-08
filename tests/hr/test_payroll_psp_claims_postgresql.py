"""Targeted native PSP document/claim review E2E.

All identities, bytes and facts are explicitly SYNTHETIC test data. These tests
do not approve norms or authenticate a real employee application. The isolated
metadata fixture installs actual deployed PSP SQL guards; full runtime-role and
cutover-migration acceptance are separate gates, not implied by this fixture.
"""
import asyncio
import os
from datetime import date
from decimal import Decimal as D
from types import SimpleNamespace
from uuid import uuid4

import pytest
import pytest_asyncio
from sqlalchemy import delete, func, insert, select, text, update
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from test_employee_foundation import employee_engine
from test_payroll_vacation_postgresql import _seed_identity
from test_payroll_tax_policy_corrections_postgresql import _install_guard_migration, tax_engine
from app.models.user import User
from app.models.payroll_psp import PayrollPSPDocument as Document, PayrollPSPClaim as Claim, PayrollPSPClaimReview as Review
from app.schemas.payroll_psp import PSPDocumentCreate, PSPClaimCreate, PSPClaimReviewCreate
from app.services.payroll_psp_claim_service import (
    register_psp_document, create_psp_claim, review_psp_claim, load_approved_psp_claim,
)
from app.services.payroll_psp_proof import digest
from app.services.payroll_psp_catalog_binding import NORMATIVE_MANIFEST_SHA256, NORMATIVE_VERSION
from app.services.payroll_psp_resolver import PSPBlocked, VerifiedIncome, resolve_psp_entitlement
from app.services.payroll_tax_evidence_service import create_tax_evidence, verify_tax_evidence

pytestmark = [pytest.mark.asyncio, pytest.mark.skipif(
    os.getenv('RUN_POSTGRES_E2E') != '1', reason='Disposable PostgreSQL required')]
MONTH = date(2026, 9, 1)
PSP_MIGRATION = 'p13psp261208_authoritative_psp.py'


@pytest_asyncio.fixture
async def psp_engine(tax_engine):
    # This file uses source/claim guards only. Native accounting/binding and
    # historical cutover scenarios belong to the full migration gate.
    # Use actual prior source/application guards, never a test substitute.
    from unittest.mock import patch
    from alembic import op
    execute = op.execute
    def isolated_execute(statement, *args, **kwargs):
        sql = str(statement).strip()
        # Metadata fixture tables are owned by the test connection itself.
        # Revoking that owner's ordinary UPDATE privilege breaks PostgreSQL's
        # owner-executed FK checks. ACL acceptance uses the separate migrated
        # schema/owner/runtime gate; every actual history/source guard runs here.
        if (sql.startswith("DO $$ BEGIN IF EXISTS")
                and "GRANT SELECT, INSERT ON payroll_psp_documents," in sql):
            return None
        return execute(statement, *args, **kwargs)
    async with tax_engine.connect() as conn:
        assert await conn.scalar(text("SELECT pg_get_userbyid(relowner)=current_user FROM pg_class WHERE oid='payroll_psp_claims'::regclass"))
    with patch.object(op, 'execute', isolated_execute):
        await _install_guard_migration(tax_engine, PSP_MIGRATION)
    yield tax_engine


async def setup_case(db):
    company, creator, employee, contract = await _seed_identity(db)
    reviewer = User(email=f'psp-reviewer-{uuid4().hex}@example.test', password_hash='SYNTHETIC-ONLY',
        first_name='Independent', last_name='Reviewer', is_active=True)
    second_reviewer = User(email=f'psp-second-{uuid4().hex}@example.test', password_hash='SYNTHETIC-ONLY',
        first_name='Second', last_name='Reviewer', is_active=True)
    db.add_all([reviewer, second_reviewer])
    await db.flush()
    return SimpleNamespace(company=company, creator=creator, employee=employee,
                           contract=contract, reviewer=reviewer, second_reviewer=second_reviewer)


async def doc(db, case, *, kind='application', subject='employee', received=date(2026, 1, 3),
              key=None, source='uploaded_copy', archive=None, content=None, evidence=None,
              issued=None, valid_from=None, valid_to=None):
    key = key or 'SYNTHETIC-DOC-' + uuid4().hex
    values = dict(request_key=key, document_kind=kind, subject_key=subject,
        issued_on=evidence.issued_on if evidence else (issued or date(2026, 1, 3)), received_on=received,
        valid_from=evidence.valid_from if evidence else valid_from, valid_to=evidence.valid_to if evidence else valid_to,
        document_number=evidence.document_number if evidence else None,
        internal_registration_id=key, source_kind=source,
        content_media_type='text/plain' if source == 'uploaded_copy' else None,
        archive_reference=archive, existing_tax_evidence_id=evidence.id if evidence else None)
    raw = (content if content is not None else f'SYNTHETIC TEST DOCUMENT {kind} {subject}'.encode()) if source == 'uploaded_copy' else None
    return await register_psp_document(db, company_id=case.company.id, employee_id=case.employee.id,
        data=PSPDocumentCreate(**values), actor_id=case.creator.id, content_bytes=raw)


def claim_input(application, *, key=None, parent=None, kind='application', grounds=None,
                children=None, events=None, threshold=False, received=None):
    return PSPClaimCreate(request_key=key or 'SYNTHETIC-CLAIM-' + uuid4().hex,
        supersedes_id=parent, received_on=received or application.received_on, event_kind=kind,
        facts=dict(application_document_id=application.id, employer_elected=True,
            grounds=grounds or [dict(category='base')], children=children or [], events=events or [],
            threshold_multiplier_elected=threshold,
            other_parent_not_using_multiplier=True if threshold else None,
            prohibited_simultaneous_budget_income=False))


async def register_claim(db, case, application, **kwargs):
    data = claim_input(application, **kwargs)
    return await create_psp_claim(db, company_id=case.company.id, employee_id=case.employee.id,
                                 data=data, actor_id=case.creator.id)


def review_input(decision='approved', month=MONTH):
    return PSPClaimReviewCreate(decision=decision, review_month=month,
                                review_reference='SYNTHETIC independent document/content review')


async def approve(db, case, request, *, actor=None, decision='approved', month=MONTH):
    return await review_psp_claim(db, company_id=case.company.id, claim_id=request.id,
        data=review_input(decision, month), actor_id=actor or case.reviewer.id)


async def load(db, case, *, month=MONTH, claim_id=None):
    return await load_approved_psp_claim(db, company_id=case.company.id, employee_id=case.employee.id,
                                        income_month=month, claim_id=claim_id)


def calculate(case, verified, *, month=MONTH, amount='4000.00'):
    return resolve_psp_entitlement(income_month=month, company_id=case.company.id,
        employee_id=case.employee.id, claim=verified,
        incomes=(VerifiedIncome('SYNTHETIC-WAGE', case.company.id, case.employee.id, month, D(amount)),))


async def test_real_native_claim_requires_independent_review_and_remains_valid_later_month(psp_engine):
    async with AsyncSession(psp_engine, expire_on_commit=False) as db:
        case = await setup_case(db)
        application = await doc(db, case)
        request = await register_claim(db, case, application)
        with pytest.raises(PSPBlocked, match='PENDING_PSP_FACTS'):
            await load(db, case)
        with pytest.raises(PSPBlocked, match='INDEPENDENT_CLAIM_REVIEWER'):
            await approve(db, case, request, actor=case.creator.id)
        review = await approve(db, case, request)
        await db.commit()
        assert review.normative_manifest_sha256 == NORMATIVE_MANIFEST_SHA256
        assert review.normative_version == NORMATIVE_VERSION
        assert calculate(case, await load(db, case)).applied == D('1664')
        assert calculate(case, await load(db, case, month=date(2026, 12, 1)), month=date(2026, 12, 1)).applied == D('1664')
        assert await db.scalar(select(func.count()).select_from(Claim).where(Claim.company_id == case.company.id)) == 1
        assert await db.scalar(select(func.count()).select_from(Review).where(Review.company_id == case.company.id)) == 1


async def test_document_claim_and_review_are_idempotent_but_conflicting_keys_are_rejected(psp_engine):
    async with AsyncSession(psp_engine, expire_on_commit=False) as db:
        case = await setup_case(db)
        application = await doc(db, case, key='SYNTHETIC-SAME-DOC')
        assert (await doc(db, case, key='SYNTHETIC-SAME-DOC')).id == application.id
        with pytest.raises(PSPBlocked, match='DOCUMENT_REQUEST_KEY_CONFLICT'):
            await doc(db, case, key='SYNTHETIC-SAME-DOC', content=b'SYNTHETIC CHANGED BYTES')
        request = await register_claim(db, case, application, key='SYNTHETIC-SAME-CLAIM')
        assert (await register_claim(db, case, application, key='SYNTHETIC-SAME-CLAIM')).id == request.id
        changed = claim_input(application, key='SYNTHETIC-SAME-CLAIM')
        changed.facts.employer_elected = False
        with pytest.raises(PSPBlocked, match='CLAIM_REQUEST_KEY_CONFLICT'):
            await create_psp_claim(db, company_id=case.company.id, employee_id=case.employee.id,
                                   data=changed, actor_id=case.creator.id)
        review = await approve(db, case, request)
        assert (await approve(db, case, request)).id == review.id
        with pytest.raises(PSPBlocked, match='CLAIM_REVIEW_IS_ALREADY_IMMUTABLE'):
            await approve(db, case, request, actor=case.second_reviewer.id)
        await db.commit()


async def test_paper_archive_has_real_reference_without_fake_number_or_file(psp_engine):
    async with AsyncSession(psp_engine, expire_on_commit=False) as db:
        case = await setup_case(db)
        application = await doc(db, case, source='paper_archive', archive='SYNTHETIC cabinet A volume 7 entry 3')
        request = await register_claim(db, case, application)
        await approve(db, case, request)
        await db.commit()
        assert application.document_number is None and application.content_bytes is None
        assert application.content_sha256 is None
        assert 'content_bytes' not in repr(request.payload['document_manifest'])
        assert calculate(case, await load(db, case)).applied == D('1664')


async def test_cross_company_document_and_native_claim_are_not_reusable(psp_engine):
    async with AsyncSession(psp_engine, expire_on_commit=False) as db:
        first, second = await setup_case(db), await setup_case(db)
        foreign = await doc(db, first)
        with pytest.raises(PSPBlocked, match='DOCUMENT_MEMBERSHIP_OR_OWNERSHIP'):
            await register_claim(db, second, foreign)
        request = await register_claim(db, first, foreign)
        await approve(db, first, request)
        with pytest.raises(PSPBlocked, match='PSP_CLAIM_NOT_FOUND|PSP_CONTEXT_ANCHOR_IS_NOT_LATEST_APPROVED'):
            await load(db, second, claim_id=request.id)
        await db.commit()


async def test_incomplete_requested_category_does_not_get_approved_as_zero_or_base(psp_engine):
    async with AsyncSession(psp_engine, expire_on_commit=False) as db:
        case = await setup_case(db)
        application = await doc(db, case)
        request = await register_claim(db, case, application,
            grounds=[dict(category='student_no_budget_stipend', status='student_no_budget_scholarship')])
        with pytest.raises(PSPBlocked, match='MISSING_REQUIRED_DOCUMENT'):
            await approve(db, case, request)
        assert await db.scalar(select(Review.id).where(Review.claim_id == request.id)) is None
        with pytest.raises(PSPBlocked, match='PENDING_PSP_FACTS'):
            await load(db, case)
        await db.commit()


async def test_child_combination_is_derived_from_reviewed_native_documents(psp_engine):
    async with AsyncSession(psp_engine, expire_on_commit=False) as db:
        case = await setup_case(db)
        application = await doc(db, case)
        first = await doc(db, case, kind='birth_or_parentage_or_foreign_age', subject='child-a')
        second = await doc(db, case, kind='birth_or_parentage_or_foreign_age', subject='child-b')
        medical = await doc(db, case, kind='child_under16_moh_conclusion', subject='child-b')
        children = [dict(key='child-a', born_on='2016-01-03', relationship='parent',
            was_maintained_in_eligible_period=True, disabled_during_eligible_period=False, document_ids=[first.id]),
            dict(key='child-b', born_on='2018-01-03', relationship='parent',
            was_maintained_in_eligible_period=True, disabled_during_eligible_period=True, document_ids=[second.id, medical.id])]
        request = await register_claim(db, case, application, children=children,
            grounds=[dict(category='children_two_plus'), dict(category='disabled_child')], threshold=True)
        await approve(db, case, request)
        await db.commit()
        result = calculate(case, await load(db, case), amount='9000')
        assert result.selected_key == 'children_combined'
        assert result.applied == D('4160') and result.income_limit == D('9320')


async def test_subject_mismatch_blocks_documentary_review(psp_engine):
    async with AsyncSession(psp_engine, expire_on_commit=False) as db:
        case = await setup_case(db)
        application = await doc(db, case)
        birth = await doc(db, case, kind='birth_or_parentage_or_foreign_age', subject='wrong-child')
        with pytest.raises(PSPBlocked, match='DOCUMENT_SUBJECT_MISMATCH'):
            await register_claim(db, case, application,
                grounds=[dict(category='disabled_child')], children=[dict(key='real-child', born_on='2016-01-03',
                    relationship='parent', was_maintained_in_eligible_period=True,
                    disabled_during_eligible_period=True, document_ids=[birth.id])])
        assert await db.scalar(select(Claim.id).where(Claim.company_id == case.company.id)) is None


async def test_genuine_generic_verified_evidence_reuse_preserves_native_identity_and_dates(psp_engine):
    async with AsyncSession(psp_engine, expire_on_commit=False) as db:
        case = await setup_case(db)
        evidence = await create_tax_evidence(db, company_id=case.company.id, employee_id=case.employee.id,
            document_type='SYNTHETIC study and no budget scholarship certificate', document_number='SYNTHETIC-STUDENT-7',
            issued_on=date(2026, 1, 3), valid_from=date(2026, 1, 3), valid_to=date(2026, 12, 31),
            entitlement_type='benefit', entitlement_code='STUDENT_PSP_169_1_3', created_by=case.creator.id)
        with pytest.raises(PSPBlocked, match='GENERIC_EVIDENCE_REQUIRES_GENUINE'):
            await doc(db, case, kind='study_and_no_budget_scholarship_certificate',
                source='existing_tax_evidence', evidence=evidence)
        await verify_tax_evidence(db, company_id=case.company.id, evidence_id=evidence.id,
                                 verified_by=case.reviewer.id, approved=True)
        reused = await doc(db, case, kind='study_and_no_budget_scholarship_certificate',
                           source='existing_tax_evidence', evidence=evidence)
        application = await doc(db, case)
        request = await register_claim(db, case, application,
            grounds=[dict(category='student_no_budget_stipend', status='student_no_budget_scholarship',
                          document_ids=[reused.id])])
        await approve(db, case, request)
        await db.commit()
        assert reused.existing_tax_evidence_id == evidence.id
        assert reused.source_evidence_snapshot['document_number'] == evidence.document_number
        assert reused.archive_reference is None and reused.content_bytes is None
        assert calculate(case, await load(db, case)).applied == D('2496')


async def test_later_receipt_not_issued_date_controls_monthly_entitlement(psp_engine):
    async with AsyncSession(psp_engine, expire_on_commit=False) as db:
        case = await setup_case(db)
        application = await doc(db, case, received=date(2026, 9, 27))
        request = await register_claim(db, case, application)
        await approve(db, case, request)
        await db.commit()
        assert await load(db, case, month=date(2026, 8, 1)) is None
        result = calculate(case, await load(db, case))
        assert result.applied == D('1664')  # full monthly benefit, no daily proration


async def test_late_received_violation_affects_historical_month_and_cannot_use_old_anchor(psp_engine):
    from app.services.payroll_psp_claim_context import load_approved_psp_claim_context
    async with AsyncSession(psp_engine, expire_on_commit=False) as db:
        case = await setup_case(db)
        application = await doc(db, case)
        original = await register_claim(db, case, application)
        await approve(db, case, original)
        notice = await doc(db, case, issued=date(2026, 10, 12), received=date(2026, 12, 3),
                          content=b'SYNTHETIC signed notice: violation occurred 2026-10-12')
        update_claim = await register_claim(db, case, application, parent=original.id,
            kind='violation_notice', received=date(2026, 12, 3), events=[dict(
                kind='verified_169_2_4_violation', occurred_on='2026-10-12',
                subject_key='employee', document_ids=[notice.id])])
        with pytest.raises(PSPBlocked, match='PENDING_PSP_FACTS'):
            await load(db, case, month=date(2026, 11, 1))
        assert calculate(case, await load(db, case)).applied == D('1664')
        await approve(db, case, update_claim, month=date(2026, 12, 1))
        await db.commit()
        context = await load_approved_psp_claim_context(db, company_id=case.company.id,
            employee_id=case.employee.id, income_month=date(2026, 11, 1))
        assert context.proof['anchor_id'] == update_claim.id
        assert context.proof['lifecycle_events'][0]['occurred_on'] == '2026-10-12'
        result = calculate(case, context.verified_claim, month=date(2026, 11, 1))
        assert result.applied == D('0') and result.reason == 'RIGHT_SUSPENDED_BY_169_2_4'
        assert calculate(case, await load(db, case)).applied == D('1664')
        with pytest.raises(PSPBlocked, match='PSP_CONTEXT_ANCHOR_IS_NOT_LATEST_APPROVED'):
            await load(db, case, month=date(2026, 11, 1), claim_id=original.id)


@pytest.mark.parametrize('received', [date(2026, 11, 5), date(2026, 12, 5)])
async def test_native_medical_renewal_keeps_old_month_and_uses_actual_receipt(psp_engine, received):
    async with AsyncSession(psp_engine, expire_on_commit=False) as db:
        case = await setup_case(db)
        application = await doc(db, case)
        old = await doc(db, case, kind='adult_disability_pension_certificate',
                        valid_from=date(2026, 1, 3), valid_to=date(2026, 10, 31))
        grounds = [dict(category='disability_i_ii', status='group_ii', document_ids=[old.id])]
        original = await register_claim(db, case, application, grounds=grounds)
        await approve(db, case, original)
        renewal = await doc(db, case, kind='adult_disability_pension_certificate',
            issued=date(2026, 11, 1), received=received, valid_from=date(2026, 11, 1),
            valid_to=date(2027, 10, 31))
        update_claim = await register_claim(db, case, application, parent=original.id,
            kind='status_event', received=received,
            grounds=[dict(category='disability_i_ii', status='group_ii', document_ids=[old.id, renewal.id])])
        await approve(db, case, update_claim, month=received.replace(day=1))
        await db.commit()
        assert calculate(case, await load(db, case)).applied == D('2496')
        november_claim = await load(db, case, month=date(2026, 11, 1))
        if received.month == 12:
            with pytest.raises(PSPBlocked, match='DOCUMENT_REVIEW_OR_STATUS_EVENT_REQUIRED'):
                calculate(case, november_claim, month=date(2026, 11, 1))
        else:
            result = calculate(case, november_claim, month=date(2026, 11, 1))
            assert result.applied == D('2496')
            assert str(renewal.id) in result.candidates[0].document_ids
        assert calculate(case, await load(db, case, month=date(2026, 12, 1)),
                         month=date(2026, 12, 1)).applied == D('2496')


async def test_new_pending_withdrawal_is_explicitly_blocked_and_not_ignored(psp_engine):
    async with AsyncSession(psp_engine, expire_on_commit=False) as db:
        case = await setup_case(db)
        application = await doc(db, case)
        original = await register_claim(db, case, application)
        await approve(db, case, original)
        instruction = await doc(db, case, received=date(2026, 9, 5), issued=date(2026, 9, 5))
        data = claim_input(instruction, parent=original.id, kind='withdrawal')
        data.facts.employer_elected = False
        withdrawal = await create_psp_claim(db, company_id=case.company.id, employee_id=case.employee.id,
                                           data=data, actor_id=case.creator.id)
        with pytest.raises(PSPBlocked, match='PENDING_PSP_FACTS'):
            await load(db, case)
        # The lifecycle is implemented. An actual withdrawal must still name
        # its prospective effective month; receipt alone must not invent it.
        with pytest.raises(PSPBlocked, match='EXPLICIT_PROSPECTIVE_WITHDRAWAL_MONTH_REQUIRED'):
            await approve(db, case, withdrawal)


async def test_two_successor_reviews_serialize_to_one_approved_lineage(psp_engine):
    async with AsyncSession(psp_engine, expire_on_commit=False) as db:
        case = await setup_case(db)
        application = await doc(db, case)
        original = await register_claim(db, case, application)
        await approve(db, case, original)
        left = await register_claim(db, case, application, parent=original.id, kind='change')
        right = await register_claim(db, case, application, parent=original.id, kind='change')
        await db.commit()
        identifiers = (case.company.id, case.reviewer.id, left.id, right.id)

    async def worker(identifier):
        async with AsyncSession(psp_engine, expire_on_commit=False) as db:
            try:
                review = await review_psp_claim(db, company_id=identifiers[0], claim_id=identifier,
                    data=review_input(), actor_id=identifiers[1])
                await db.commit()
                return ('approved', review.claim_id)
            except PSPBlocked as exc:
                await db.rollback()
                return ('blocked', exc.code)

    outcomes = await asyncio.wait_for(asyncio.gather(worker(identifiers[2]), worker(identifiers[3])), timeout=20)
    assert sorted(result[0] for result in outcomes) == ['approved', 'blocked']
    assert next(result[1] for result in outcomes if result[0] == 'blocked') == 'STALE_CLAIM_REVIEW_PARENT'


async def test_transaction_rollback_does_not_leave_approved_claim_without_its_request(psp_engine):
    async with AsyncSession(psp_engine, expire_on_commit=False) as db:
        case = await setup_case(db)
        application = await doc(db, case)
        await db.commit()
        with pytest.raises(RuntimeError, match='SYNTHETIC rollback'):
            async with db.begin_nested():
                request = await register_claim(db, case, application)
                await approve(db, case, request)
                raise RuntimeError('SYNTHETIC rollback')
        assert await db.scalar(select(func.count()).select_from(Claim).where(Claim.company_id == case.company.id)) == 0
        assert await db.scalar(select(func.count()).select_from(Review).where(Review.company_id == case.company.id)) == 0
        await db.commit()


@pytest.mark.parametrize('which', ['document', 'claim', 'review'])
@pytest.mark.parametrize('operation', ['update', 'delete', 'truncate'])
async def test_deployed_sql_guards_reject_native_history_mutation(psp_engine, which, operation):
    async with AsyncSession(psp_engine, expire_on_commit=False) as db:
        case = await setup_case(db)
        application = await doc(db, case)
        request = await register_claim(db, case, application)
        review = await approve(db, case, request)
        await db.commit()
        model, identifier, changed = {
            'document': (Document, application.id, dict(document_number='SYNTHETIC forged rewrite')),
            'claim': (Claim, request.id, dict(received_on=date(2026, 1, 4))),
            'review': (Review, review.id, dict(review_reference='SYNTHETIC rewritten review')),
        }[which]
        with pytest.raises(DBAPIError):
            async with db.begin_nested():
                if operation == 'update':
                    await db.execute(update(model).where(model.id == identifier).values(**changed))
                elif operation == 'delete':
                    await db.execute(delete(model).where(model.id == identifier))
                else:
                    await db.execute(text('TRUNCATE ' + model.__tablename__ + ' CASCADE'))
        assert calculate(case, await load(db, case)).applied == D('1664')


async def test_raw_sql_self_review_and_forged_hash_cannot_bypass_service(psp_engine):
    async with AsyncSession(psp_engine, expire_on_commit=False) as db:
        case = await setup_case(db)
        application = await doc(db, case)
        request = await register_claim(db, case, application)
        await db.commit()
        values = dict(company_id=case.company.id, claim_id=request.id, decision='approved', review_month=MONTH,
            reviewed_fingerprint=request.fingerprint, document_manifest=request.payload['document_manifest'],
            document_manifest_sha256=digest(request.payload['document_manifest']), normative_version=NORMATIVE_VERSION,
            normative_manifest_sha256=NORMATIVE_MANIFEST_SHA256, review_reference='SYNTHETIC SQL bypass attempt',
            reviewed_by=case.creator.id)
        with pytest.raises(DBAPIError):
            async with db.begin_nested():
                await db.execute(insert(Review).values(**values))
                await db.execute(text('SET CONSTRAINTS ALL IMMEDIATE'))
        values.update(reviewed_by=case.reviewer.id, reviewed_fingerprint='0' * 64)
        with pytest.raises(DBAPIError):
            async with db.begin_nested():
                await db.execute(insert(Review).values(**values))
                await db.execute(text('SET CONSTRAINTS ALL IMMEDIATE'))
        assert await db.scalar(select(Review.id).where(Review.claim_id == request.id)) is None

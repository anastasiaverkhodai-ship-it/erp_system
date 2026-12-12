"""Synthetic cross-employer events, actual native review and SQL context replay."""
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
from test_payroll_psp_claims_postgresql import psp_engine, setup_case, doc, register_claim, approve, load, calculate
from test_payroll_income_classification_postgresql import classification_engine, minimum_month_engine
from test_payroll_psp_recovery_postgresql import recovery_engine
from test_payroll_psp_cutover_migration_postgresql import _change
from test_payroll_psp_prior_employer import prior_event, OLD_END, NEW_START
from app.models.payroll_psp import PayrollPSPClaim as Claim
from app.services.payroll_psp_claim_context import load_approved_psp_claim_context
from app.services.payroll_psp_proof import canonical, digest
from app.services.payroll_psp_resolver import PSPBlocked, DocumentKind as K
from app.services.payroll_tax_policy_correction_source import snapshot_row

pytestmark = [pytest.mark.asyncio, pytest.mark.skipif(
    os.getenv('RUN_POSTGRES_E2E') != '1', reason='Disposable PostgreSQL required')]
MIGRATION = 'p13rehire261212_psp_prior_employer.py'
SEP, OCT = date(2026, 9, 1), date(2026, 10, 1)
APPROVED_APP_RECEIPT = date(2026, 9, 15)


@pytest_asyncio.fixture
async def prior_engine(recovery_engine):
    await _install_guard_migration(recovery_engine, 'p13pspmed261212_psp_child_documentation.py')
    await _install_guard_migration(recovery_engine, MIGRATION)
    yield recovery_engine


async def hire(db, *, receipt=APPROVED_APP_RECEIPT):
    case = await setup_case(db)
    case.company.edrpou = '12345678'
    case.contract.start_date = NEW_START
    await db.flush()
    case.app = await doc(db, case, issued=NEW_START, received=receipt)
    return case


async def prior(db, case, *, received=APPROVED_APP_RECEIPT, issued=date(2026, 9, 12), kind=K.PRIOR_EMPLOYER_PSP):
    evidence = await doc(db, case, kind=kind.value, subject='UA:87654321', issued=issued, received=received,
                         content=b'SYNTHETIC previous employer benefit use on dismissal, income month September')
    event = prior_event(case.contract.id)
    event['document_ids'] = [evidence.id]
    return event


@pytest.mark.parametrize('late', [False, True])
async def test_prior_psp_denies_only_dismissal_month_and_preserves_receipt_and_event_dates(prior_engine, late):
    async with AsyncSession(prior_engine, expire_on_commit=False) as db:
        case = await hire(db)
        received = date(2026, 10, 12) if late else APPROVED_APP_RECEIPT
        event = await prior(db, case, received=received)
        args = {}
        if late:
            first = await register_claim(db, case, case.app)
            await approve(db, case, first)
            assert calculate(case, await load(db, case)).applied == D('1664')
            args = dict(kind='status_event', parent=first.id, received=received)
        req = await register_claim(db, case, case.app, events=[event], **args)
        with pytest.raises(PSPBlocked, match='PENDING_PSP_FACTS'):
            await load(db, case)
        with pytest.raises(PSPBlocked, match='INDEPENDENT_CLAIM_REVIEWER'):
            await approve(db, case, req, actor=case.creator.id)
        await approve(db, case, req, month=OCT if late else SEP)
        await db.commit()
        for month, expected in [(SEP, D(0)), (OCT, D('1664'))]:
            ctx = await load_approved_psp_claim_context(db, company_id=case.company.id, employee_id=case.employee.id,
                                                        income_month=month)
            result = calculate(case, ctx.verified_claim, month=month)
            assert result.applied == expected
            if month == SEP:
                assert result.reason == 'PSP_ALREADY_APPLIED_BY_PREVIOUS_EMPLOYER'
            assert ctx.verified_claim.received_on == APPROVED_APP_RECEIPT
            assert req.received_on == received
            source = ctx.proof['lifecycle_events'][0]
            assert source['occurred_on'] == OLD_END.isoformat()
            assert source['previous_psp']['new_start_date'] == NEW_START.isoformat()
            params = dict(co=case.company.id, emp=case.employee.id, month=month, proof=json.dumps(canonical(ctx.proof)),
                          ids=json.dumps(list(result.income_source_ids)), pure=json.dumps(canonical(asdict(result))))
            assert await db.scalar(text('''SELECT erp_psp_claim_context(:co,:emp,:month)=CAST(:proof AS jsonb)
                AND erp_psp_entitlement(:co,:emp,erp_psp_context_facts(erp_psp_claim_context(:co,:emp,:month)),
                   :month,4000,CAST(:ids AS jsonb))=erp_psp_numeric_entitlement(CAST(:pure AS jsonb))'''), params)
        conn = await db.connection()
        with pytest.raises(DBAPIError, match='Cannot remove prior employer PSP documentary history'):
            async with conn.begin_nested():
                await _change(conn, _migration(MIGRATION).downgrade)
        assert calculate(case, await load(db, case)).applied == 0


@pytest.mark.parametrize('variant', ['start', 'contract', 'identity', 'kind', 'issue', 'receipt'])
async def test_cannot_invent_native_hire_or_prior_document(prior_engine, variant):
    async with AsyncSession(prior_engine, expire_on_commit=False) as db:
        case = await hire(db)
        event = await prior(db, case, kind=K.PASSPORT if variant == 'kind' else K.PRIOR_EMPLOYER_PSP,
                            issued=SEP if variant == 'issue' else date(2026, 9, 12),
                            received=OCT if variant == 'receipt' else APPROVED_APP_RECEIPT)
        if variant == 'start':
            event['previous_psp']['new_start_date'] = date(2026, 9, 11)
        if variant == 'contract':
            event['previous_psp']['new_contract_id'] += 100000
        if variant == 'identity':
            event['previous_psp']['new_employer_key'] = 'UA:99999999'
        with pytest.raises(PSPBlocked, match='PREVIOUS_PSP_'):
            await register_claim(db, case, case.app, events=[event])
        assert await db.scalar(select(Claim.id).where(Claim.company_id == case.company.id)) is None


async def test_sql_rejects_rehashed_date_amount_or_employer_changes(prior_engine):
    async with AsyncSession(prior_engine, expire_on_commit=False) as db:
        case = await hire(db)
        req = await register_claim(db, case, case.app, events=[await prior(db, case)])
        await db.commit()
        for key, value in [('income_month', '2026-08-01'), ('new_start_date', '2026-09-11'),
                           ('new_employer_key', 'UA:87654321'), ('amount_applied', '0.00')]:
            row = deepcopy(snapshot_row(req))
            row['payload']['data']['facts']['events'][0]['previous_psp'][key] = value
            row['fingerprint'] = digest(row['payload'])
            with pytest.raises(DBAPIError, match='Prior PSP must match|Verified prior PSP amount'):
                async with db.begin_nested():
                    await db.execute(text('''SELECT erp_psp_facts_check(
                        jsonb_populate_record(NULL::payroll_psp_claims,CAST(:row AS jsonb)))'''),
                        dict(row=json.dumps(canonical(row))))
        await approve(db, case, req)
        assert calculate(case, await load(db, case)).applied == 0

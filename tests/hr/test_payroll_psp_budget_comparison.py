"""Private credit comparison never authorizes or reserves a payment."""
from copy import deepcopy
from unittest.mock import AsyncMock, patch

import pytest
from httpx import ASGITransport, AsyncClient
from pydantic import ValidationError

from app.schemas.payroll_psp_budget_comparison import BudgetComparison
from app.services.payroll_psp_budget_comparison import allocate_principal
from app.services.payroll_psp_recovery_plan import RecoveryError
from test_payroll_psp_recovery_api import setup


PATH = '/companies/42/payroll-psp-recovery/cases/8/personal-budget-comparison?as_of=2027-01-26'
SERVICE = 'app.services.payroll_psp_budget_comparison.compare_budget_credits'
PERMISSIONS = {'journal_entries.read', 'employees.read'}


def payload():
    return dict(reconciliation_sha256='1'*64, credits=[
        dict(evidence_id=1, document_id=2, document_sha256='2'*64,
             taxpayer_identity='SYNTHETIC taxpayer', declaration_reference='SYNTHETIC declaration',
             payment_reference='SYNTHETIC transfer', operation_reference='SYNTHETIC credit 1',
             credit_year=2027, credited_on='2027-01-25', operation='credit',
             principal='10.00', penalty='1.02', shares=[dict(revision_id=11, principal='10')])])


@pytest.mark.parametrize('bad', [
    {'operation': 'reverse'}, {'operation': 'transfer'}, {'principal': 10.0},
    {'principal': '10.001'}, {'penalty': '-1.02'}, {'credited_on': 1800835200},
    {'document_id': True}, {'approved': True}, {'document_sha256': 'x'*64},
    {'shares': [{'revision_id': 11, 'principal': 10.0}]},
])
def test_strict_credit_candidate_rejects_ambiguous_values(bad):
    data = payload()
    data['credits'][0].update(bad)
    with pytest.raises(ValidationError):
        BudgetComparison.model_validate(data)


@pytest.mark.parametrize('delta, peak, error', [
    ('-1', '0', 'Signed'), ('9.99', '0', 'exceeds'), ('20', '90.01', 'overlaps'),
])
def test_no_month_can_consume_more_than_its_free_correction(delta, peak, error):
    credits = BudgetComparison.model_validate(payload()).credits
    source = dict(delta=delta, employer_pit_peak=peak, corrected_pit='100',
                  employer_ledger_outstanding='100', payroll_period_id=5, revision_id=11)
    receipt = dict(principal='10', penalty='1.02', evidence_id=1)
    with pytest.raises(RecoveryError, match=error):
        allocate_principal([source], [receipt], credits)


def test_several_receipts_cannot_consume_the_same_remaining_principal_twice():
    data = payload()
    data['credits'].append(dict(deepcopy(data['credits'][0]), evidence_id=2,
                                payment_reference='SYNTHETIC other', operation_reference='SYNTHETIC credit 2'))
    source = dict(delta='19.99', employer_pit_peak='0', corrected_pit='100',
                  employer_ledger_outstanding='100', payroll_period_id=5, revision_id=11)
    receipts = [dict(principal='10', penalty='1.02', evidence_id=i) for i in (1, 2)]
    with pytest.raises(RecoveryError, match='exceeds'):
        allocate_principal([source], receipts, BudgetComparison.model_validate(data).credits)


@pytest.mark.asyncio
@pytest.mark.parametrize('missing', [None, 'journal_entries.read', 'employees.read'])
async def test_two_company_permissions_and_no_write(missing):
    app, db, checked = setup(PERMISSIONS - {missing})
    with patch(SERVICE, AsyncMock(return_value={'status': 'MATCHED_PENDING_REVIEW'})) as operation:
        async with AsyncClient(transport=ASGITransport(app=app), base_url='http://test') as client:
            response = await client.post(PATH, json=payload())
    if missing:
        assert response.status_code == 403
        operation.assert_not_awaited()
    else:
        assert response.status_code == 200 and set(checked) == PERMISSIONS
        assert operation.await_args.kwargs['company_id'] == 42
        assert operation.await_args.kwargs['case_id'] == 8
    db.commit.assert_not_awaited()
    db.flush.assert_not_awaited()


@pytest.mark.asyncio
async def test_invalid_claims_and_unreadable_sources_do_not_echo_identifiers():
    app, db, _ = setup(PERMISSIONS)
    with patch(SERVICE, AsyncMock(side_effect=ValueError('SYNTHETIC taxpayer'))) as operation:
        async with AsyncClient(transport=ASGITransport(app=app), base_url='http://test') as client:
            invalid = await client.post(PATH, json=dict(payload(), approved='SYNTHETIC taxpayer'))
            assert invalid.status_code == 422 and 'SYNTHETIC' not in invalid.text
            operation.assert_not_awaited()
            conflict = await client.post(PATH, json=payload())
            assert conflict.status_code == 409 and 'SYNTHETIC' not in conflict.text
    db.commit.assert_not_awaited()

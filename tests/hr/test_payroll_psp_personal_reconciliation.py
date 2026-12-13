"""Company permissions, privacy and principal attribution. All values are synthetic."""
from decimal import Decimal as D
from datetime import date
from unittest.mock import AsyncMock, patch

import pytest
from httpx import ASGITransport, AsyncClient

from app.services.payroll_psp_personal_reconciliation import _attribute, _reference
from app.services.payroll_psp_recovery_plan import RecoveryError
from test_payroll_psp_recovery_api import setup


def pit(before, after, peak='0'):
    return dict(original_pit=D(before), corrected_pit=D(after), delta=D(after)-D(before), employer_pit_peak=D(peak))


@pytest.mark.parametrize('received,prior,expected', [
    ('317.52', '0', 'EXACT_PRINCIPAL'),
    ('317.51', '0', 'PER_REVISION_ALLOCATION_REQUIRED'),
    ('100', '217.52', 'PER_REVISION_ALLOCATION_REQUIRED'),
    ('0', '0', 'PENALTY_ONLY'),
])
def test_exact_batch_or_ambiguous_partial_allocation(received, prior, expected):
    sources = [pit('420.48', '720', '420.48'), pit('0', '18')]
    assert _attribute(sources, principal=D(received), withheld=D(prior)) == expected
    if expected == 'EXACT_PRINCIPAL':
        assert [x['documented_personal_principal'] for x in sources] == [D('299.52'), D(18)]
    else:
        assert all('documented_personal_principal' not in x for x in sources)


def test_signed_credit_cannot_be_ignored_or_relabelled_as_another_month():
    sources = [pit('437.48', '420.48'), pit('0', '22')]
    assert _attribute(sources, principal=D(5), withheld=D(0)) == 'SIGNED_ALLOCATION_REQUIRED'
    with pytest.raises(RecoveryError, match='net correction'):
        _attribute(sources, principal=D('5.01'), withheld=D(0))


@pytest.mark.parametrize('peak,personal,collected', [
    ('420.49', '299.52', '0'), ('420.49', '1', '0'), ('520.49', '199.52', '100'),
])
def test_reject_one_cent_company_overlap(peak, personal, collected):
    with pytest.raises(RecoveryError, match='overlaps'):
        _attribute([pit('420.48', '720', peak)], principal=D(personal), withheld=D(collected))


def test_salary_collection_is_not_counted_as_an_additional_personal_payment():
    sources = [pit('420.48', '720', '520.48')]
    assert _attribute(sources, principal=D('199.52'), withheld=D('100')) == 'EXACT_PRINCIPAL'
    assert sources[0]['documented_personal_principal'] == D('199.52')


def test_detect_reference_aliases_without_equating_different_transactions():
    assert _reference('SYNTHETIC １２３') == _reference(' synthetic 1 2 3 ')
    assert _reference('SYNTHETIC 123') != _reference('SYNTHETIC 124')


PATH = '/companies/42/payroll-psp-recovery/cases/8/personal-reconciliation?as_of=2027-01-21'
SERVICE = 'app.services.payroll_psp_personal_reconciliation.reconcile_personal_repayment'
REQUIRED = {'employees.read', 'journal_entries.read'}


@pytest.mark.asyncio
@pytest.mark.parametrize('missing', [None, 'employees.read', 'journal_entries.read'])
async def test_read_requires_both_company_permissions(missing):
    app, db, checked = setup(REQUIRED - {missing})
    with patch(SERVICE, AsyncMock(return_value={'financial_application': 'BLOCKED'})) as operation:
        async with AsyncClient(transport=ASGITransport(app=app), base_url='http://test') as client:
            response = await client.get(PATH)
    if missing:
        assert response.status_code == 403
        operation.assert_not_awaited()
    else:
        assert set(checked) == REQUIRED and response.status_code == 200
        assert response.json() == {'financial_application': 'BLOCKED'}
        operation.assert_awaited_once_with(db, company_id=42, case_id=8, as_of=date(2027, 1, 21))
    db.commit.assert_not_awaited()


@pytest.mark.asyncio
async def test_document_deserialization_failure_does_not_expose_private_fields():
    app, db, _ = setup(REQUIRED)
    with patch(SERVICE, AsyncMock(side_effect=ValueError('SYNTHETIC confidential source data'))):
        async with AsyncClient(transport=ASGITransport(app=app), base_url='http://test') as client:
            response = await client.get(PATH)
    assert response.status_code == 409 and 'SYNTHETIC' not in response.text
    db.commit.assert_not_awaited()


def test_unallocated_partial_receipt_does_not_mask_cross_period_conflict():
    sources = [pit('420.48', '720', '420.48'), pit('0', '18', '0.01')]
    with pytest.raises(RecoveryError, match='overlaps'):
        _attribute(sources, principal=D(5), withheld=D(0))
    assert all('documented_personal_principal' not in row for row in sources)

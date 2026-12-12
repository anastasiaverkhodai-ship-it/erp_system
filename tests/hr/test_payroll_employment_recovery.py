"""SYNTHETIC old employee PIT evidence and exact recovery command boundaries."""
from datetime import date
from decimal import Decimal as D
from types import SimpleNamespace as Row
from unittest.mock import AsyncMock

import pytest
from pydantic import ValidationError

from app.schemas.payroll_employment_expansion import EmploymentExpansionCreate
from app.services.payroll_employment_recovery import assess_old_revisions, case_command
from app.services.payroll_psp_recovery_plan import RecoveryError
from app.services.payroll_psp_recovery_service import _stored_command
from test_payroll_employment_expansion_api import client, api, BODY, PATH


BASIS = dict(actual_withholding_evidence_ids=[8], authority_evidence_id=9)


def test_absent_recovery_retains_original_payload_and_cannot_create_debt():
    assert EmploymentExpansionCreate.model_validate(BODY).model_dump(mode='json') == BODY
    assert EmploymentExpansionCreate.model_validate(BODY | {'recovery_basis': None}).model_dump(mode='json') == BODY
    with pytest.raises(RecoveryError, match='lacks actual'):
        case_command(Row(payload=BODY))


def test_exact_old_employment_request_replays_its_own_document_ids():
    source = Row(id=11, employee_id=17, payload=BODY | dict(recovery_basis=BASIS))
    case = case_command(source)
    assert case.kind == 'pcu_169_4_4' and case.assessed_on == date(2026, 10, 29)
    assert case.actual_withholding_evidence_ids == [8] and case.authority_evidence_id == 9
    assert case.employee_id == 17 and case.employment_expansion_request_id == 11
    assert _stored_command(case.model_dump(mode='json')) == case


@pytest.mark.parametrize('bad', [
    {'actual_withholding_evidence_ids': []}, {'actual_withholding_evidence_ids': [8, 8]},
    {'actual_withholding_evidence_ids': [8, 10]}, {'actual_withholding_evidence_ids': [False]},
    {'authority_evidence_id': 8}, {'authority_evidence_id': 0}, {'authority_evidence_id': '9'},
    {'approved': True}, {'penalty_amount': '0'}, {'principal_amount': '299.52'}, {'employee_id': 55},
])
def test_request_cannot_supply_debt_amounts_or_untyped_references(bad):
    with pytest.raises(ValidationError):
        EmploymentExpansionCreate.model_validate(BODY | dict(recovery_basis=BASIS | bad))


@pytest.mark.parametrize('extra', [
    {'created_by': 22}, {'approved': True}, {'kind': 'pcu_169_2_4'},
    {'violation_claim_id': 5}, {'recalculation_anchor_request_id': 8}, {'principal_amount': '1'},
])
def test_stored_employment_command_never_inherits_a_foreign_recovery_mode(extra):
    source = Row(id=11, employee_id=17, payload=BODY | dict(recovery_basis=BASIS))
    with pytest.raises(ValidationError):
        _stored_command(case_command(source).model_dump(mode='json') | extra)


def _records():
    request = Row(id=7, company_id=3, employee_id=4, payroll_period_id=5, source_sha256='e'*64,
                  source_snapshot=dict(old_calculation_ids=[11]))
    review = Row(id=30, output_members=dict(
        replacements=[dict(original_calculation_id=11, replacement_calculation_id=12)],
        fresh=[dict(payroll_calculation_id=22)], calculation_ids=[12, 22]))
    application = Row(id=31, correction_date=date(2026, 10, 29), payroll_calculation_ids=[12, 22])
    original = dict(gross='2000.00', employer_gross='2000', insurer_gross='0', personal_income_tax='60.48',
                    military_levy='100', net='1839.52', employer_contribution='440')
    after = dict(original, personal_income_tax='360', net='1540', employer_contribution='500')
    revision = Row(id=99, company_id=3, application_id=31, original_calculation_id=11,
                   replacement_calculation_id=12, original_financial=original, replacement_financial=after)
    return request, review, application, revision


def test_employer_contribution_change_does_not_inflate_employee_principal():
    request, review, application, revision = _records()
    debt = assess_old_revisions(request, review, application, [revision])
    assert debt.principal == D('299.52') and not debt.penalty
    assert debt.correction_revision_ids == (99,)


@pytest.mark.parametrize('mutation', [
    'same_id', 'missing_old', 'duplicate_old', 'missing_new', 'foreign_application',
    'foreign_company', 'missing_output', 'same_amount', 'levy', 'net', 'gross', 'insurer',
])
def test_native_partition_and_pit_net_reconciliation_reject_conflicts(mutation):
    request, review, application, revision = _records()
    revisions = [revision]
    if mutation == 'same_id':
        review.output_members['fresh'][0]['payroll_calculation_id'] = 12
    elif mutation == 'missing_old':
        revisions.clear()
    elif mutation == 'duplicate_old':
        revisions.append(revision)
    elif mutation == 'missing_new':
        review.output_members['fresh'].clear()
    elif mutation == 'foreign_application':
        revision.application_id += 1
    elif mutation == 'foreign_company':
        revision.company_id += 1
    elif mutation == 'missing_output':
        application.payroll_calculation_ids.pop()
    elif mutation == 'same_amount':
        revision.replacement_financial = revision.original_financial.copy()
    else:
        key = {'levy': 'military_levy', 'insurer': 'insurer_gross'}.get(mutation, mutation)
        revision.replacement_financial[key] = '1.00'
    with pytest.raises(RecoveryError):
        assess_old_revisions(request, review, application, revisions)


def test_request_http_accepts_references_and_server_identity(monkeypatch):
    create = AsyncMock(return_value=Row(id=44))
    monkeypatch.setattr(api, 'request_employment_expansion', create)
    monkeypatch.setattr(api, 'request_response', AsyncMock(return_value=dict(id=44)))
    session, db = client()
    response = session.post(PATH+'/requests', json=BODY | dict(recovery_basis=BASIS))
    assert response.status_code == 201
    assert create.await_args.kwargs['data'].recovery_basis.model_dump() == BASIS
    assert create.await_args.kwargs['company_id'] == 3 and create.await_args.kwargs['actor_id'] == 7
    db.commit.assert_awaited_once()


def test_http_rejects_unverified_reference_without_persisting_expansion(monkeypatch):
    create = AsyncMock(side_effect=RecoveryError('Actual independently reviewed evidence missing'))
    monkeypatch.setattr(api, 'request_employment_expansion', create)
    session, db = client()
    response = session.post(PATH+'/requests', json=BODY | dict(recovery_basis=BASIS))
    assert response.status_code == 409 and 'evidence missing' in response.json()['detail']
    db.rollback.assert_awaited_once()
    db.commit.assert_not_awaited()

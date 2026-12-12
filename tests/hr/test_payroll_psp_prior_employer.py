"""Synthetic proof for two different employers. No real employee evidence."""
from datetime import date
from decimal import Decimal as D

import pytest
from pydantic import ValidationError

from app.schemas.payroll_psp import PSPEventFacts
from test_payroll_psp_resolver import E, Event, claim, resolve

OLD_END = date(2026, 9, 8)
NEW_START = date(2026, 9, 10)


def prior_event(contract=5):
    return dict(kind='previous_employer_psp_applied', occurred_on=OLD_END, subject_key='UA:87654321',
        category=None, document_ids=[33], previous_psp=dict(income_month='2026-09-01', amount_applied='500.00',
            new_contract_id=contract, new_start_date=NEW_START, new_employer_key='UA:12345678'))


def test_new_employer_excludes_only_actual_prior_use_month():
    event = Event(E.PRIOR_EMPLOYER_PSP, OLD_END, subject_key='UA:87654321', proof_id='SYNTHETIC')
    facts = claim(events=(event,))
    result = resolve(facts)
    assert result.applied == 0 and result.reason == 'PSP_ALREADY_APPLIED_BY_PREVIOUS_EMPLOYER'
    assert resolve(facts, month=date(2026, 10, 1)).applied == D('1664')
    assert resolve(facts, month=date(2026, 10, 1), amount='5000').applied == 0
    suspended = claim(events=(event, Event(E.VIOLATION, NEW_START, proof_id='SYNTHETIC-EXISTING')))
    assert resolve(suspended).reason == 'RIGHT_SUSPENDED_BY_169_2_4'
    assert resolve(suspended, month=date(2026, 10, 1)).reason == 'RIGHT_SUSPENDED_BY_169_2_4'


def test_legacy_proof_keeps_exact_payload_and_new_proof_keeps_all_dates():
    before = dict(kind='employment_termination', occurred_on='2026-09-08', subject_key='employee',
                  category=None, document_ids=[41])
    assert PSPEventFacts(**before).model_dump(mode='json') == before
    facts = PSPEventFacts(**prior_event()).model_dump(mode='json')
    assert facts['previous_psp']['income_month'] == '2026-09-01'
    assert facts['previous_psp']['new_start_date'] == '2026-09-10'
    assert facts['occurred_on'] == '2026-09-08'
    assert PSPEventFacts(**facts).model_dump(mode='json') == facts


@pytest.mark.parametrize('field,bad', [
    ('new_employer_key', 'UA:87654321'), ('new_employer_key', '12345678'),
    ('new_contract_id', True), ('new_contract_id', 0), ('income_month', '2026-08-01'),
    ('income_month', '2026-09-08'), ('new_start_date', '2026-09-08'),
    ('new_start_date', '2026-09-07'), ('new_start_date', '2026-10-01'),
    ('amount_applied', 0), ('amount_applied', '-10'), ('amount_applied', '1.001'),
    ('amount_applied', 'NaN'), ('amount_applied', None),
])
def test_distinct_employers_real_positive_prior_application_and_strict_chronology(field, bad):
    event = prior_event()
    event['previous_psp'][field] = bad
    with pytest.raises(ValidationError):
        PSPEventFacts(**event)


@pytest.mark.parametrize('field,bad', [
    ('subject_key', 'employee'), ('subject_key', 'UA:12345678'), ('kind', 'employment_termination'),
    ('category', 'base'), ('previous_psp', None), ('document_ids', []),
])
def test_no_missing_or_relabelled_event_evidence(field, bad):
    event = prior_event()
    event[field] = bad
    with pytest.raises(ValidationError):
        PSPEventFacts(**event)

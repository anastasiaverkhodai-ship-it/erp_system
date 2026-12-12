"""SYNTHETIC interval documents and pinned D6 physical field contract."""
from hashlib import sha256
from xml.etree import ElementTree as ET

import pytest
from pydantic import ValidationError

from app.schemas.payroll_d6_evidence import D6EvidenceCreate
from app.services.payroll_regulatory_d5_d6_workflow import digest, d6_interval_physical_fields
from app.services.payroll_regulatory_form_fields import FormFieldError, map_review_row
from app.services.payroll_regulatory_xsd_contract import ROOT, HASHES, XS


def documents(code=2):
    origin = dict(document_reference='SYNTHETIC dated workplace order or seasonal ledger',
                  valid_from='2026-09-01', valid_to='2026-09-30')
    return dict(attestation=dict(origin, order_number='00057/А', order_date='2026-08-31'),
                seasonal_production=dict(origin, code_candidate=code, issued_on='2026-08-31'))


def request(**changes):
    interval = dict(start_date='2026-09-01', end_date='2026-09-30', unit='days', quantity='15',
                    normal_quantity='30', basis_reference='SYNTHETIC interval source',
                    basis_code_candidate='ЗПЗ013А1')
    interval.update(changes)
    return dict(payroll_period_id=10, employment_contract_id=20, supersedes_id=None, applies=True,
                document_date='2026-09-30', document_reference='SYNTHETIC dated D6 review record',
                request_key='SYNTHETIC-D6-REVIEW', intervals=[interval])


def test_retained_interval_does_not_acquire_null_keys_or_a_new_fingerprint():
    source = request()
    payload = D6EvidenceCreate.model_validate(source).model_dump(mode='json', exclude={'request_key'})
    source.pop('request_key')
    assert payload == source and digest(payload) == digest(source)
    assert 'seasonal' not in d6_interval_physical_fields(payload['intervals'][0])


def test_official_season_domain_is_the_enumeration_of_the_actual_column_type():
    def read(name):
        raw = (ROOT / (name + '.xsd')).read_bytes()
        assert sha256(raw).hexdigest() == HASHES[name]
        return ET.fromstring(raw.decode('windows-1251'))

    form, common = read('J0510611'), read('common_types')
    node = form.find(f".//{XS}element[@name='T1RXXXXG16']")
    assert node.get('type') == 'SeazonColumn'
    extension = common.find(f"{XS}complexType[@name='SeazonColumn']/{XS}simpleContent/{XS}extension")
    assert extension.get('base') == 'DGSEAZON'
    enumeration = common.findall(f"{XS}simpleType[@name='DGSEAZON']/{XS}restriction/{XS}enumeration")
    assert [item.get('value') for item in enumeration] == ['1', '2', '3']


@pytest.mark.parametrize('code', [1, 2, 3])
def test_reviewed_workplace_details_encode_exact_values_without_assigning_meaning(code):
    data = D6EvidenceCreate.model_validate(request(**documents(code)))
    cells = d6_interval_physical_fields(data.intervals[0])
    result = map_review_row('d6', dict(cells, citizenship=0, insured_identity='0012345678', first_name='Test'),
                            reporting_month='2026-09')
    assert result['xml_fields']['T1RXXXXG14S'] == '00057/А'
    assert result['xml_fields']['T1RXXXXG15D'] == '31082026'
    assert result['xml_fields']['T1RXXXXG16'] == str(code)
    assert 'D6_SEASONAL_CODE_MEANING_AND_APPLICABILITY' in result['unresolved_dependencies']
    assert result['official_generation'] == 'BLOCKED' and result['statutory_mapping_approved'] is False


@pytest.mark.parametrize('bad', [0, -1, 4, True, False, '1', 1.0])
def test_binary_flags_and_unrepresentable_codes_are_rejected_end_to_end(bad):
    with pytest.raises(ValidationError):
        D6EvidenceCreate.model_validate(request(**documents(bad)))
    fields = d6_interval_physical_fields(request()['intervals'][0])
    with pytest.raises(FormFieldError, match='seasonal'):
        map_review_row('d6', dict(fields, citizenship=0, insured_identity='0012345678',
                       first_name='Test', seasonal=bad), reporting_month='2026-09')


@pytest.mark.parametrize('kind,key,value', [
    ('attestation', 'order_number', ' '), ('attestation', 'order_date', None),
    ('attestation', 'order_date', '2026-10-01'), ('seasonal_production', 'issued_on', '2026-10-01'),
    ('attestation', 'document_reference', ''), ('seasonal_production', 'document_reference', ''),
    ('attestation', 'valid_to', '2026-09-29'), ('seasonal_production', 'valid_from', '2026-09-02'),
    ('attestation', 'valid_to', '2026-08-31'), ('seasonal_production', 'valid_to', '2026-08-31'),
    ('attestation', 'approved', True), ('seasonal_production', 'statutory_mapping_approved', True),
])
def test_missing_scope_or_caller_approval_is_rejected(kind, key, value):
    facts = documents()
    facts[kind][key] = value
    with pytest.raises(ValidationError):
        D6EvidenceCreate.model_validate(request(**facts))


@pytest.mark.parametrize('kind', ['attestation', 'seasonal_production'])
def test_independent_conditional_sources_do_not_invent_the_other_field(kind):
    data = D6EvidenceCreate.model_validate(request(**{kind: documents()[kind]}))
    cells = d6_interval_physical_fields(data.intervals[0])
    assert ('seasonal' in cells) == (kind == 'seasonal_production')
    assert ('attestation_order_date' in cells) == (kind == 'attestation')

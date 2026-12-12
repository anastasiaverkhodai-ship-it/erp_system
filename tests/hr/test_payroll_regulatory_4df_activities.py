"""Synthetic documents test period isolation and complete supplemental mappings."""
from copy import deepcopy
from hashlib import sha256
import json

import pytest

from app.services.payroll_regulatory_4df_activities import ActivityEvidence, project_activities
from app.services.payroll_regulatory_form_fields import field_contract, FormFieldError


def digest(raw):
    return sha256(raw).hexdigest()


BASIS = b'SYNTHETIC separate ledger and applicability statement for this organization'
REF = 'a' * 64
OLD = 'b' * 64
RECEIPT = b'SYNTHETIC test receipt (not a regulatory decision)'


def row(amount='40.00', *, interest=False):
    data = dict(basis_sha256=digest(BASIS),gross_accrued=amount,pit_accrued='7.20',
                pit_remitted='7.20',levy_accrued='2.00',levy_remitted='2.00')
    if not interest:
        data['gross_paid'] = amount
    return data


def facts(*, amount='40.00', reference=REF, legacy=False, grant=True):
    data = dict(schema='4df-activity-evidence-v1', employer='98765432', reference=reference,
                period='2020-06' if legacy else '2026-09', quarter=2 if legacy else None,
                scope_basis_sha256=digest(BASIS),grants=[],section_i_grant_controls=[])
    if legacy:
        data['section_ii'] = {'historical_military_levy':row(amount)}
        return data
    data['section_ii'] = dict(interest=row(amount,interest=True),lottery=row(amount),
                              prisoner_of_war_work=row(amount))
    if grant:
        data['grants'] = [dict(taxpayer_identity='0012345678',basis_sha256=digest(BASIS),
            agreement_number='SYNTHETIC-001',agreement_date='2026-09-01',deadline='2026-10-11',
            purpose='SYNTHETIC funding',performed_on='2026-09-18',contract_amount='200.00',
            paid_amount=amount,used_as_intended='25.00',used_otherwise='7.00',
            returned_total='5.00',returned_misused='3.00')]
        for code,value in [('201',amount), ('202','7.00'), ('203','3.00')]:
            data['section_i_grant_controls'].append(dict(taxpayer_identity='0012345678',income_code=code,
                basis_sha256=digest(BASIS),gross_accrued=value,gross_paid=value))
    return data


def evidence(data):
    raw = json.dumps(data,sort_keys=True).encode()
    return ActivityEvidence(raw,digest(raw),{digest(BASIS):BASIS})


def project(data, before=None, report_type='correction', **kwargs):
    args = dict(employer='98765432',period=data['period'],quarter=data['quarter'],reference=REF)
    if before is not None:
        args.update(report_type=report_type,previous=evidence(before),previous_reference=OLD,
                    receipt=RECEIPT,receipt_sha256=digest(RECEIPT))
    args.update(kwargs)
    return project_activities(evidence(data), **args)


def test_all_59_physical_fields_across_distinct_periods_without_historical_leakage():
    original = project(facts())
    assert len(original['section_ii'])==17 and len(original['section_iii'][0]['cells'])==12
    assert 'T3RXXXXG11' not in original['section_iii'][0]['cells']
    current = project(facts(), facts(reference=OLD,amount='39.00'))
    assert current['official_generation']=='BLOCKED' and not current['regulator_accepted']
    assert len(current['section_ii']) == 34
    assert current['section_ii']['R0202G03A']=='39.00'
    assert current['section_ii']['R0201G03A']=='40.00'
    assert 'R0201G03' not in current['section_ii']
    prior,new = current['section_iii']
    assert [prior['row_number'],new['row_number']] == [1,2]
    assert prior['cells']['T3RXXXXG11']=='1' and new['cells']['T3RXXXXG11']=='0'
    assert prior['cells']['T3RXXXXG08']=='39.00' and new['cells']['T3RXXXXG08']=='40.00'
    assert new['cells']['T3RXXXXG02S']=='0012345678' and new['cells']['T3RXXXXG04D']=='01092026'
    history = project(facts(legacy=True),facts(legacy=True,reference=OLD,amount='39.00'))
    assert len(history['section_ii'])==12 and not history['section_iii']
    assert set(history['section_ii']).isdisjoint(current['section_ii'])
    tags = set(history['section_ii']) | set(current['section_ii']) | set(new['cells'])
    assert len(tags)==59
    assert tags == {f['xml_tag'] for f in field_contract('4df')['fields'] if f['section'] in ('section_ii','section_iii')}


def test_multiple_grants_aggregate_by_person_and_code_once():
    current=facts()
    extra=deepcopy(current['grants'][0])
    extra['agreement_number']='SYNTHETIC-002'
    current['grants'].append(extra)
    with pytest.raises(FormFieldError,match='reconciliation'):
        project(current)
    for control,amount in zip(current['section_i_grant_controls'],['80.00','14.00','6.00']):
        control.update(gross_accrued=amount,gross_paid=amount)
    assert len(project(current)['section_iii'])==2


@pytest.mark.parametrize('bad', [
    lambda d:d['grants'][0].update(performed_on='2026-09-31'),
    lambda d:d['grants'][0].update(agreement_date='2026-09-20'),
    lambda d:d['grants'][0].update(returned_misused='6.00'),
    lambda d:d['grants'][0].update(taxpayer_identity=12345678),
    lambda d:d['grants'].append(d['grants'][0]),
    lambda d:d['section_i_grant_controls'][0].update(gross_accrued='0.00'),
    lambda d:d['section_i_grant_controls'][0].update(income_code='101'),
    lambda d:d['section_i_grant_controls'][0].update(taxpayer_identity='1111111111'),
    lambda d:d['section_i_grant_controls'].pop(),
    lambda d:d['section_ii'].update(historical_military_levy=row()),
    lambda d:d['section_ii']['lottery'].update(gross_paid='1.011'),
    lambda d:d['section_ii']['interest'].update(gross_paid='20.00'),
    lambda d:d['section_ii']['interest'].update(pit_accrued='-1.00'),
    lambda d:d['section_ii'].pop('interest'),
    lambda d:d['section_ii']['lottery'].update(basis_sha256='e'*64),
    lambda d:d.update(employer='00000000'),
    lambda d:d.update(approved=True),
])
def test_invalid_or_unverifiable_activity_blocks_review(bad):
    current=facts()
    bad(current)
    with pytest.raises(FormFieldError):
        project(current)


def test_historical_quarter_and_input_fingerprints_are_not_inferred():
    current = facts(legacy=True)
    before = facts(legacy=True,reference=OLD,amount='39.00')
    with pytest.raises(FormFieldError):
        project(current)
    for kw in [dict(quarter=1),dict(report_type='new'),dict(receipt=None),dict(previous_reference=REF),
               dict(receipt_sha256='0'*64),dict(period='2020-04')]:
        with pytest.raises(FormFieldError):
            project(current,before,**kw)
    proof = evidence(facts())
    for bad in [ActivityEvidence(proof.statement+b' ',proof.expected_sha256,proof.documents),
                ActivityEvidence(proof.statement,proof.expected_sha256,{digest(BASIS):b'changed'})]:
        with pytest.raises(FormFieldError):
            project_activities(bad,employer='98765432',period='2026-09',reference=REF)

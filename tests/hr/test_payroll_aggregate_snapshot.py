"""Aggregate membership cannot be inferred from unordered calculation IDs."""
import json
from copy import deepcopy
import pytest
from test_payroll_regulatory_correction_projection import sample
from app.services.payroll_regulatory_correction_projection import build_correction_projection, seal_projection
from app.services.payroll_regulatory_aggregate_snapshot_store import prepare_aggregate, digest
from app.services.payroll_regulatory_correction_snapshot_store import CorrectionSnapshotError


def fixture():
    control, delta = sample()
    control.update(active_calculation_ids=[12, 22], excluded_historical_calculation_ids=[11, 21])
    delta.update(active_calculation_ids=[12, 22], historical_calculation_ids=[11, 21], baseline_calculation_ids=[11, 21])
    sealed = seal_projection(build_correction_projection(control, delta))
    chain = dict(company_id=1, payroll_period_id=2, status='REVISION_CHAIN_VERIFIED',
        data_origin='PERSISTED_POSTGRESQL', official_generation='BLOCKED',
        active_calculation_ids=[12,22], historical_calculation_ids=[11,21],
        immediate_predecessors=[dict(original_calculation_id=11,replacement_calculation_id=12),
                                dict(original_calculation_id=21,replacement_calculation_id=22)])
    rows = [dict(id=i, company_id=1, payroll_period_id=2, employment_contract_id=c,
                 employee_id=c, revision=v) for i,c,v in [(11,1,1),(12,1,2),(21,2,1),(22,2,2)]]
    return sealed, chain, rows


def check(sealed, chain, rows):
    return prepare_aggregate(sealed, chain, rows, company_id=1, payroll_period_id=2, report_kind='d1')


def test_order_independent_aggregate_identity_and_hash():
    sealed, chain, rows = fixture()
    expected = check(sealed, chain, rows)
    assert check(sealed, chain, list(reversed(rows))) == expected
    payload = json.loads(expected['projection_json'])
    assert digest(payload) == expected['projection_sha256']
    assert len(payload['members']) == 2
    assert payload['approved_mappings'] == 0
    assert payload['official_generation'] == 'BLOCKED'


@pytest.mark.parametrize('mutation', ['foreign_company','foreign_period','cross_contract',
    'cross_employee','missing_row','duplicate_row','missing_pair','duplicate_pair','cross_pair',
    'bad_seal','mapping_approved','history_missing','baseline_wrong','revision_gap'])
def test_unsafe_membership_rejected(mutation):
    sealed, chain, rows = deepcopy(fixture())
    if mutation == 'foreign_company': rows[0]['company_id']=9
    elif mutation == 'foreign_period': rows[0]['payroll_period_id']=9
    elif mutation == 'cross_contract': rows[0]['employment_contract_id']=2
    elif mutation == 'cross_employee': rows[0]['employee_id']=9
    elif mutation == 'missing_row': rows.pop()
    elif mutation == 'duplicate_row': rows.append(rows[0])
    elif mutation == 'missing_pair': chain['immediate_predecessors'].pop()
    elif mutation == 'duplicate_pair': chain['immediate_predecessors'].append(chain['immediate_predecessors'][0])
    elif mutation == 'cross_pair':
        chain['immediate_predecessors'][0]['original_calculation_id']=21
        chain['immediate_predecessors'][1]['original_calculation_id']=11
    elif mutation == 'bad_seal': sealed['digest']='0'*64
    elif mutation == 'mapping_approved':
        sealed['payload']['official_form_fields_verified']=True
        sealed=seal_projection(sealed['payload'])
    elif mutation == 'history_missing': chain['historical_calculation_ids']=[11]
    elif mutation == 'baseline_wrong':
        sealed['payload']['baseline_calculation_ids']=[11]
        sealed=seal_projection(sealed['payload'])
    elif mutation == 'revision_gap': rows[1]['revision']=4
    with pytest.raises(CorrectionSnapshotError): check(sealed,chain,rows)

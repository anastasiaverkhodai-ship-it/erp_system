"""Synthetic payment after an advance. No real payroll documents."""
from copy import deepcopy
from decimal import Decimal as D

import pytest

from app.services.payroll_paid_income_calculation import PaidIncomeError, allocate_remaining_net
from app.services.payroll_psp_recovery_paid_plan import recovery_paid_residual
from app.services.payroll_psp_recovery_paid_source import verify_prior_payment_after_advance

ADV = dict(gross='1100.00', net='847.00', pit='198.00', levy='55.00')
SOURCE = dict(advance_id=21, journal_id=31)
SLICE = dict(settlement_id='advance:21', slices=[dict(calculation_line_id=41, gross='1100.00')])
BODY = dict(schema='PAYROLL_PAID_INCOME_V1', previous_sources=[SOURCE], previous_allocations=[ADV],
            component_issue=None, component_evidence=dict(body=dict(previous=[SLICE])))


def check(body):
    verify_prior_payment_after_advance(payment_body=body, previous=SOURCE, allocation=ADV, advance_slices=SLICE)


def test_actual_two_stage_earning_release_and_partial_debt_collection():
    check(BODY)
    monthly = dict(gross='4000', pit='720', levy='200')
    partial = allocate_remaining_net(**monthly, previous=[ADV], cash='770')
    assert partial == dict(gross='1000.00', pit='180.00', levy='50.00', net='770.00')
    previous = [dict(source_key='advance:21', allocation=ADV), dict(source_key='payment:22', allocation=partial)]
    paid = recovery_paid_residual(**monthly, previous=previous, reclassified_principal='0',
                                  principal='100', penalty='0', same_income=False, cash='1363')
    assert paid['allocation'] == dict(gross='1900.00', pit='342.00', levy='95.00', net='1463.00')
    assert paid['settlement']['recovery_other_income_principal'] == '100.00'
    assert paid['tax_remittance_inferred'] is False
    for name in monthly:
        assert sum(D(row[name]) for row in (ADV, partial, paid['allocation'])) == D(monthly[name])


@pytest.mark.parametrize('bad', [
    'schema', 'advance', 'journal', 'split', 'amount', 'missing', 'extra', 'slice', 'issue',
])
def test_equal_net_and_rehashed_metadata_cannot_substitute_sources(bad):
    body = deepcopy(BODY)
    if bad == 'schema':
        body['schema'] = 'PAYROLL_PAID_INCOME_V2'
    elif bad == 'advance':
        body['previous_sources'][0]['advance_id'] = 22
    elif bad == 'journal':
        body['previous_sources'][0]['journal_id'] = 32
    elif bad == 'split':
        body['previous_allocations'][0].update(pit='199', levy='54')
    elif bad == 'amount':
        body['previous_allocations'][0]['net'] = '847.01'
    elif bad == 'missing':
        body['previous_allocations'] = []
    elif bad == 'extra':
        body['previous_sources'].append(SOURCE)
    elif bad == 'slice':
        body['component_evidence']['body']['previous'][0]['slices'][0]['calculation_line_id'] = 99
    elif bad == 'issue':
        body['component_issue'] = 'unverified'
    with pytest.raises(PaidIncomeError):
        check(body)

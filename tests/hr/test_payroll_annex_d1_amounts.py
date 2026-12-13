"""Synthetic full D1 sources. No database or accepted filings."""
from copy import deepcopy

import pytest

from app.services.payroll_annex_d1_amounts import amount_changes
from app.services.payroll_regulatory_form_document import build_original_form_preview
from app.services.payroll_regulatory_form_fields import FormFieldError
from tests.hr.test_payroll_regulatory_form_document import header
from tests.hr.test_payroll_regulatory_form_fields import row


MONTH = '2026-09'


def _preview(rows):
    return build_original_form_preview('d1', reporting_month=MONTH, rows=rows,
                                       header=header('d1'), tax_office_code='2601')


def _sources():
    current = dict(row('d1'), income_month=9, employment_days=30)
    after = [dict(current, insured_identity='0012345679', first_name='Інша'), current]
    before = deepcopy(after)
    before[1].update(gross_accrued='9900.00', usc_base='9900.00', usc_accrued='2178.00')
    return before, after


@pytest.mark.parametrize('reverse, direction, sign', [(False, '2', ''), (True, '3', '-')])
def test_one_positive_delta_with_separate_economic_sign(reverse, direction, sign):
    before, after = _sources()
    if reverse:
        before, after = after, before
    args = (MONTH, before, after, _preview(before), _preview(after))
    original = deepcopy(args)
    changes, positions, dependencies, totals, signed = amount_changes(*args)
    assert args == original
    cells, = changes
    assert positions == [2] and cells['T1RXXXXG7S'] == '0012345678'
    assert cells['T1RXXXXG9'] == direction
    assert cells['T1RXXXXG16'] == cells['T1RXXXXG17'] == '100.00'
    assert cells['T1RXXXXG20'] == '22.00'
    assert not {'T1RXXXXG25', 'T1RXXXXG14', 'T1RXXXXG18', 'T1RXXXXG19'} & cells.keys()
    assert totals == dict(R01G16='100.00', R01G17='100.00', R01G20='22.00')
    assert signed == dict(gross_accrued=sign+'100.00', usc_base=sign+'100.00', usc_accrued=sign+'22.00')
    assert {'D1_CORRECTION_DELTA_SOURCE', 'D1_CORRECTION_EMPLOYMENT_DAYS_REVIEW',
            'D1_BASE_CAP_MINIMUM_AND_CATEGORY_RECONCILIATION'} <= dependencies


def test_opposite_people_never_cancel_physical_rows():
    before, after = _sources()
    before[0].update(gross_accrued='10100.00', usc_base='10100.00', usc_accrued='2222.00')
    changed, positions, _, totals, signed = amount_changes(MONTH, before, after, _preview(before), _preview(after))
    assert positions == [1, 2] and [item['T1RXXXXG9'] for item in changed] == ['3', '2']
    assert totals == dict(R01G16='200.00', R01G17='200.00', R01G20='44.00')
    assert signed == dict(gross_accrued='0.00', usc_base='0.00', usc_accrued='0.00')


@pytest.mark.parametrize('patch', [
    dict(first_name='Зміна'), dict(employment_days=29), dict(income_month=10),
    dict(correction_marker=0), dict(correction_marker=None), dict(accrual_type=2),
    dict(sick_days=1), dict(minimum_base_difference='0.00'), dict(insured_category='2'),
    dict(gross_accrued='9899.00'), dict(usc_accrued='2178.00'), dict(usc_accrued='2177.99'),
    dict(usc_accrued='2200.01'), dict(usc_base=None), dict(usc_base='9999.99'),
    dict(usc_accrued=2200.0), dict(gross_accrued='10000.001'),
])
def test_unsupported_rows_are_rejected_before_total_reconciliation(patch):
    before, after = _sources()
    after[1].update(patch)
    with pytest.raises(FormFieldError) as error:
        amount_changes(MONTH, before, after, {}, {})
    assert 'preview scope' not in str(error.value)


@pytest.mark.parametrize('failure', ['duplicate', 'order', 'missing', 'unchanged', 'offset', 'extra', 'wrong_form'])
def test_reject_ambiguity_and_inconsistent_full_sources(failure):
    before, after = _sources()
    if failure == 'duplicate':
        before[0]['insured_identity'] = after[0]['insured_identity'] = after[1]['insured_identity']
    elif failure == 'order':
        after.reverse()
    elif failure == 'missing':
        before.pop()
    elif failure == 'unchanged':
        before = deepcopy(after)
    previous, draft = _preview(before), _preview(after)
    if failure == 'offset':
        # The same wrong offset in both totals would preserve the signed difference.
        previous['totals']['gross_accrued'] = '19900.01'
        draft['totals']['gross_accrued'] = '20000.01'
    elif failure == 'extra':
        draft['totals']['minimum_base_difference'] = '0.00'
    elif failure == 'wrong_form':
        previous['form_code'] = 'J0510411'
    with pytest.raises(FormFieldError):
        amount_changes(MONTH, before, after, previous, draft)


def test_detail_edit_with_one_person_cannot_move_money_between_retained_periods():
    from app.services.payroll_annex_d1_amounts import check_detail_balances

    before, _ = _sources()
    before[0].update(insured_identity=before[1]['insured_identity'], income_month=8)
    check_detail_balances(before, [dict(item, first_name='Ім’я') for item in before])
    with pytest.raises(FormFieldError, match='months'):
        check_detail_balances(before, [dict(before[0], income_month=9), dict(before[1], income_month=8)])

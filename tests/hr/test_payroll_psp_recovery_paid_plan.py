from decimal import Decimal as D
import pytest
from app.services.payroll_psp_recovery_paid_plan import recovery_paid_residual
from app.services.payroll_paid_income_calculation import PaidIncomeError,allocate_remaining_net


def solve(**updates):
    data=dict(gross='4000',pit='720',levy='200',reclassified_principal='299.52',previous=[],
              principal='100',penalty='0',same_income=True,cash='3279.52')
    data.update(updates)
    return recovery_paid_residual(**data)


def test_original_and_new_pit_do_not_auto_withhold_the_uncollected_principal():
    out=solve()
    assert out['allocation']==dict(gross='4000.00',pit='520.48',levy='200.00',net='3279.52')
    assert out['baseline_pit_attribution']=='420.48'
    assert D('720')-D(out['allocation']['pit'])==D('199.52')


def test_native_original_partial_payment_is_consumed_once():
    prior=allocate_remaining_net(gross='4000',pit='420.48',levy='200',previous=[],cash='1000')
    out=solve(previous=[dict(source_key='payment:1',allocation=prior)],cash='2279.52')
    for key in ('gross','pit','levy'):
        assert D(prior[key])+D(out['allocation'][key])==D({'gross':'4000','pit':'520.48','levy':'200'}[key])


def test_zero_cash_still_has_real_remaining_gross_and_tax_attribution():
    prior=allocate_remaining_net(gross='4000',pit='420.48',levy='200',previous=[],cash='3080')
    out=solve(previous=[dict(source_key='payment:1',allocation=prior)],principal='299.52',cash='0')
    assert out['allocation']['gross']=='354.52' and out['allocation']['net']=='0.00'
    assert D(prior['pit'])+D(out['allocation']['pit'])==D('720')
    assert D(prior['levy'])+D(out['allocation']['levy'])==D('200')


def test_penalty_never_becomes_personal_income_tax():
    out=solve(principal='299.52',penalty='299.52',cash='2780.48')
    assert out['allocation']['pit']=='720.00'
    assert out['settlement']['recovery_penalty']=='299.52'
    assert out['allocation']['net']=='3080.00'


def test_old_debt_collected_from_new_income_keeps_new_pit_unchanged():
    out=solve(reclassified_principal='0',principal='299.52',same_income=False,cash='2780.48')
    assert out['allocation']==dict(gross='4000.00',pit='720.00',levy='200.00',net='3080.00')
    assert out['settlement']['recovery_other_income_principal']=='299.52'
    assert out['settlement']['recovery_same_income_principal']=='0.00'


@pytest.mark.parametrize('change',[{'cash':'3279.53'},{'cash':'3279.51'},{'reclassified_principal':'300'},
    {'principal':'300'},{'pit':'719.99'},{'gross':'4000.01'},
    {'same_income':1},{'cash':True},{'principal':float('nan')}])
def test_changed_financial_source_or_guessed_attribution_does_not_balance(change):
    with pytest.raises(PaidIncomeError):solve(**change)


def test_duplicate_old_source_cannot_replace_missing_membership():
    p=dict(source_key='payment:1',allocation=dict(gross='100',pit='10',levy='5',net='85'))
    with pytest.raises(PaidIncomeError,match='Unique'):solve(previous=[p,p])


def test_tax_refund_mix_requires_separate_coordinated_allocation():
    p=dict(source_key='payment:1',allocation=dict(gross='100',pit='-10',levy='5',net='105'))
    with pytest.raises(PaidIncomeError,match='signed'):solve(previous=[p])


def test_balanced_money_cannot_prove_same_earning_lineage():
    same=solve();other=solve(same_income=False)
    assert same['allocation']['pit']=='520.48' and other['allocation']['pit']=='420.48'
    assert other['settlement']['recovery_other_income_principal']=='100.00'
    # Native original/replacement IDs, not this arithmetic, must authenticate
    # the attribution. Both balanced alternatives cannot be auto-approved.

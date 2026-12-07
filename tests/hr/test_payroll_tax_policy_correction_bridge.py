"""Tax correction evidence distinguishes earned gross from taxable bases."""
from copy import deepcopy
import pytest
from app.services.payroll_tax_policy_correction_projection import reconcile_base_bridge
from app.services.payroll_tax_policy_correction_source import TaxPolicyCorrectionError


def row(component,gross,base,tax,*,benefit='0',floor=None,ceiling=None,rate=None,exempt=False):
    rate=rate or {'personal_income_tax':'.18','military_levy':'.05','unified_social_contribution':'.22'}[component]
    return dict(component=component,gross_base_amount=gross,base_amount=base,
        amount=tax,benefit_amount_applied=benefit,minimum_base_amount_applied=floor,
        maximum_base_amount_applied=ceiling,rate=rate,exemption_applied=exempt,
        sources=[dict(source_amount=gross)])


def test_psp_bridge_preserves_gross_and_separates_pit_deduction():
    proof=reconcile_base_bridge([row('personal_income_tax','10000','9000','1620',benefit='1000'),
        row('military_levy','10000','10000','500'),row('unified_social_contribution','10000','10000','2200')])
    assert proof['totals']['personal_income_tax']['gross']=='10000'
    assert proof['totals']['personal_income_tax']['benefit']=='1000'
    assert proof['totals']['personal_income_tax']['taxable_base']=='9000'
    assert proof['totals']['military_levy']['benefit']=='0'


def test_usc_minimum_and_maximum_have_distinct_source_bridges():
    floor=reconcile_base_bridge([row('unified_social_contribution','2000','3000','660',floor='3000')])
    assert floor['totals']['unified_social_contribution']['floor_addition']=='1000'
    ceiling=reconcile_base_bridge([row('unified_social_contribution','2000','2000','440',ceiling='3000'),
        row('unified_social_contribution','3000','1000','220',ceiling='3000')])
    assert ceiling['totals']['unified_social_contribution']['ceiling_reduction']=='2000'
    assert ceiling['totals']['unified_social_contribution']['gross']=='5000'
    assert ceiling['totals']['unified_social_contribution']['taxable_base']=='3000'


def test_component_rounding_is_shared_across_employee_contracts():
    values=[row('personal_income_tax','.03','.03','.01'),row('personal_income_tax','.03','.03','0')]
    assert reconcile_base_bridge(values)['totals']['personal_income_tax']['tax']=='0.01'
    values[1]['amount']='.01'
    with pytest.raises(TaxPolicyCorrectionError,match='cumulative'):
        reconcile_base_bridge(values)


def test_exempt_income_and_severance_remain_explicit_sources():
    exempt=row('personal_income_tax','100','0','0',exempt=True)
    severance=dict(row('unified_social_contribution','100','0','0'),severance=True)
    proof=reconcile_base_bridge([exempt,severance])
    assert proof['totals']['personal_income_tax']['excluded']=='100'
    assert proof['totals']['unified_social_contribution']['excluded']=='100'


@pytest.mark.parametrize('bad',[
    row('personal_income_tax','10000','10000','1800',benefit='1000'),
    row('military_levy','10000','9000','450',benefit='1000'),
    row('unified_social_contribution','2000','3000','660'),
    row('unified_social_contribution','3000','2000','440'),
    row('unified_social_contribution','2000','2500','550',floor='3000'),
    row('personal_income_tax','100','100','18',exempt=True),
    row('personal_income_tax','100','100','NaN'),
])
def test_invalid_base_adjustments_are_rejected(bad):
    with pytest.raises(TaxPolicyCorrectionError):
        reconcile_base_bridge([bad])


def test_missing_or_changed_source_gross_is_rejected():
    value=row('personal_income_tax','10000','9000','1620',benefit='1000')
    for sources in ([],[dict(source_amount='9000')]):
        changed=deepcopy(value);changed['sources']=sources
        with pytest.raises(TaxPolicyCorrectionError,match='source gross'):
            reconcile_base_bridge([changed])

from copy import deepcopy
import pytest
from app.services.payroll_regulatory_d5_d6_workflow import d6_interval_physical_fields,D5D6WorkflowError


def interval(**values):
    return dict(start_date='2026-09-01',end_date='2026-09-30',basis_reference='SYNTHETIC reviewed interval',
        basis_code_candidate='ЗПЗ013А1',unit='days',quantity='15',normal_quantity='30',**values)


def test_native_day_and_full_month_norm_stay_distinct():
    data=interval();old=deepcopy(data)
    assert d6_interval_physical_fields(data)==dict(start_day=1,end_day=30,special_service_code='ЗПЗ013А1',service_days=15,normal_days=30)
    assert data==old


def test_hours_are_losslessly_split_without_invented_days():
    data=interval();data.update(unit='hours',quantity='15.5',normal_quantity='160.25')
    assert d6_interval_physical_fields(data)==dict(start_day=1,end_day=30,special_service_code='ЗПЗ013А1',
        service_hours=15,service_minutes=30,normal_hours=160,normal_minutes=15)


@pytest.mark.parametrize('patch',[
    dict(quantity='1.5'),dict(normal_quantity='29.5'),dict(unit='hours',quantity='1.001'),
    dict(unit='hours',normal_quantity='160.001'),dict(start_date='2026-08-31'),
    dict(basis_code_candidate='ЗПЗ013А!')])
def test_unrepresentable_source_requires_correction_not_silent_rounding(patch):
    data=interval();data.update(patch)
    with pytest.raises(D5D6WorkflowError):d6_interval_physical_fields(data)


def test_missing_candidate_code_stays_missing_not_a_default():
    data=interval();data['basis_code_candidate']=None
    assert 'special_service_code' not in d6_interval_physical_fields(data)

from datetime import date
from decimal import Decimal as D
from types import SimpleNamespace as Row
import pytest
from pydantic import ValidationError
from app.schemas.payroll_income_classification import IncomeClassificationCreate
from app.services.payroll_income_classification_proof import (IncomeClassificationError as Error,
    native_wage_classification,validate_signed_dates,validate_frozen_classification)


def calculation(**changes):
    values=dict(id=10,company_id=1,minimum_wage_assessment=dict(status='assessed',request=dict(
        manual_adjustment_category='ordinary_salary',manual_adjustment_reference='SYNTHETIC genuine reviewed wage order')))
    values.update(changes);return Row(**values)


def source(amount='-1000'):
    return (Row(id=20,company_id=1,payroll_calculation_id=10,line_type='manual_adjustment',amount=D(amount)),
        Row(id=3,start_date=date(2026,9,1),end_date=date(2026,9,30)),
        Row(start_date=date(2026,9,3),end_date=date(2026,9,28)))


@pytest.mark.parametrize('amount',['1000','-1000','0'])
def test_native_signed_dates_reconcile_in_both_directions(amount):
    line,period,contract=source(amount)
    validate_signed_dates(line,period,contract,{date(2026,9,10):D(amount)*D('.4'),date(2026,9,20):D(amount)*D('.6')})


def test_zero_earning_cannot_hide_opposite_signed_dates():
    with pytest.raises(Error):validate_signed_dates(*source('0'),{date(2026,9,10):D(100),date(2026,9,20):D(-100)})


@pytest.mark.parametrize('days',[
    {},{date(2026,9,2):D('-1000')},{date(2026,9,29):D('-1000')},
    {date(2026,9,10):D('-999')},{date(2026,9,10):D('-1001'),date(2026,9,20):D('1')},
    {date(2026,9,10):D('NaN')},{date(2026,9,10):D('-1000.001')},
])
def test_signed_dates_fail_closed_on_wrong_scope_sum_sign_precision(days):
    with pytest.raises(Error):validate_signed_dates(*source(),days)


@pytest.mark.parametrize('assessment',[None,{},dict(status='assessed'),
    dict(status='assessed',request=dict(manual_adjustment_category='hardship',manual_adjustment_reference='SYNTHETIC')),
    dict(status='assessed',request=dict(manual_adjustment_category='ordinary_salary',manual_adjustment_reference=''))])
def test_frozen_minimum_wage_category_is_not_guessed(assessment):
    with pytest.raises(Error):native_wage_classification(calculation(minimum_wage_assessment=assessment))


def test_typed_claim_rejects_non_salary_or_user_actor():
    values=dict(line_id=20,request_key='SYNTHETIC',classification='ordinary_salary',document_reference='SYNTHETIC wage classification')
    assert IncomeClassificationCreate(**values).dates is None
    for extra in (dict(classification='hardship'),dict(classification='salary'),dict(actor_id=7),dict(company_id=8)):
        with pytest.raises(ValidationError):IncomeClassificationCreate.model_validate(values|extra)


def test_exact_independent_review_cannot_be_forged_or_used_across_companies():
    calc=calculation();line,_,_=source()
    request=Row(id=1,company_id=1,line_id=20,created_by=7,fingerprint='a'*64,source_sha256='b'*64,
        source_snapshot=dict(minimum_wage_classification=native_wage_classification(calc)))
    values=dict(company_id=1,request_id=1,line_id=20,reviewed_by=8,reviewed_fingerprint='a'*64,reviewed_source_sha256='b'*64)
    validate_frozen_classification(request,Row(**values),line,calc)
    for extra in (dict(company_id=2),dict(reviewed_by=7),dict(reviewed_fingerprint='c'*64),dict(line_id=21)):
        with pytest.raises(Error):validate_frozen_classification(request,Row(**(values|extra)),line,calc)


def test_changed_native_reference_cannot_inherit_old_classification():
    calc=calculation();line,_,_=source()
    request=Row(id=1,company_id=1,line_id=20,created_by=7,fingerprint='a',source_sha256='b',
        source_snapshot=dict(minimum_wage_classification=native_wage_classification(calc)))
    review=Row(company_id=1,request_id=1,line_id=20,reviewed_by=8,reviewed_fingerprint='a',reviewed_source_sha256='b')
    calc.minimum_wage_assessment['request']['manual_adjustment_reference']='SYNTHETIC different underlying wage order'
    with pytest.raises(Error,match='changed across correction lineage'):
        validate_frozen_classification(request,review,line,calc)


def test_psp_allocations_retain_signed_dated_parts_for_policy_reappearance():
    # Staged integration helper: two disjoint windows with the same policy must
    # retain both pieces; their min/max envelope alone cannot prove attribution.
    from app.services.payroll_psp_monthly_service import decision_allocations
    calc=Row(id=10,gross_amount=D(3000));salary=Row(id=1,line_type='salary');manual=Row(id=2,line_type='manual_adjustment')
    groups=[dict(component=Row(value='personal_income_tax'),profile=None,rule=None,rate=Row(id=1),calc=calc,
        amount=D(3000),base=D(3000),benefit=D(0),sources=[(salary,D(4000),date(2026,9,1),date(2026,9,30)),
            (manual,D(-400),date(2026,9,1),date(2026,9,14)),(manual,D(-600),date(2026,9,20),date(2026,9,30))])]
    source=next(row for row in decision_allocations([calc],{10:groups})[0]['sources'] if row['payroll_calculation_line_id']==2)
    assert source['source_amount']=='-1000'
    assert source['reviewed_income_parts']==[
        dict(source_amount='-400',income_effective_from='2026-09-01',income_effective_to='2026-09-14'),
        dict(source_amount='-600',income_effective_from='2026-09-20',income_effective_to='2026-09-30')]

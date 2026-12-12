"""Boundaries that prevent guessed attribution or relabelling non-wage income."""
from copy import deepcopy
from datetime import date
from decimal import Decimal as D
from types import SimpleNamespace as Row
import pytest
from app.models.payroll import PayrollCalculationLine
from app.services.payroll_tax_policy_correction_source import canonical, snapshot_row, source_hash
from app.services.payroll_regulatory_income_source_binding import (
    validate_earned_days, validate_retained_income, RegulatoryIncomeSourceError,
)


def sources(kind='manual_adjustment', amount=D('-100')):
    line=PayrollCalculationLine(id=7,company_id=1,payroll_calculation_id=3,line_no=1,line_type=kind,
        amount=amount,quantity=D(1),rate=amount,currency_code='UAH')
    calc=Row(id=3,minimum_wage_assessment={'status':'assessed'})
    period=Row(start_date=date(2026,9,1),end_date=date(2026,9,30))
    contract=Row(start_date=date(2026,9,10),end_date=date(2026,9,20))
    income=canonical(dict(payroll_calculation_line_id=7,calculation_id=3,amount=amount,
        source_effective_from=None,source_effective_to=None,income_month=period.start_date,
        classification='salary',source_proof=dict(schema='payroll-psp-income-source-v2',
            calculation_id=3,earning_line=snapshot_row(line),correction_basis_sha256=source_hash(calc.minimum_wage_assessment))))
    return line,calc,period,contract,income


@pytest.mark.parametrize('amount',[D('-100'),D('100'),D(0)])
def test_signed_dates_keep_the_actual_sign_and_exact_earned_dates(amount):
    line,_,period,contract,_=sources(amount=amount)
    days={date(2026,9,10):amount*D('.4'),date(2026,9,20):amount*D('.6')}
    proof=validate_earned_days(days,line=line,period=period,contract=contract)
    assert [row['earned_on'] for row in proof]==['2026-09-10','2026-09-20']
    assert sum(D(row['amount']) for row in proof)==amount


@pytest.mark.parametrize('days',[
    {date(2026,9,9):D('-100')}, {date(2026,9,21):D('-100')},
    {date(2026,8,31):D('-100')}, {date(2026,9,10):D('-100.001')},
    {date(2026,9,10):D('-110'),date(2026,9,11):D('10')}, {},
])
def test_outside_employment_period_fractional_or_cancelling_dates_are_blocked(days):
    line,_,period,contract,_=sources()
    with pytest.raises(RegulatoryIncomeSourceError):
        validate_earned_days(days,line=line,period=period,contract=contract)


@pytest.mark.parametrize('mutation',['amount','classification','date','native_line'])
def test_retained_psp_evidence_cannot_be_relabelled_for_reporting(mutation):
    line,calc,period,_,income=sources()
    validate_retained_income(income,line,calc,period)
    forged=deepcopy(income)
    if mutation=='amount':forged['amount']='100'
    elif mutation=='classification':forged['classification']='severance'
    elif mutation=='date':forged['source_effective_from']='2026-09-09'
    else:forged['source_proof']['earning_line']['id']=8
    with pytest.raises(RegulatoryIncomeSourceError):validate_retained_income(forged,line,calc,period)


def test_actual_severance_is_not_a_salary_candidate():
    line,calc,period,_,income=sources(kind='severance',amount=D(100))
    with pytest.raises(RegulatoryIncomeSourceError,match='classification'):
        validate_retained_income(income,line,calc,period)


def test_native_numeric_representation_after_reload_preserves_original_proof():
    line,calc,period,_,income=sources(amount=D(100))
    income['amount']=100
    income['source_proof']['earning_line'].update(quantity=1,rate=100,amount=100)
    original=deepcopy(income)
    validate_retained_income(income,line,calc,period)
    assert income==original


@pytest.mark.parametrize('key,value',[('id','7'),('id',True),('quantity',True),('rate',100.0),
    ('amount','NaN'),('quantity','1.0001'),('source_effective_from','2026-09-10')])
def test_numeric_reload_compatibility_does_not_weaken_identity_dates_or_amounts(key,value):
    line,calc,period,_,income=sources(amount=D(100))
    income['source_proof']['earning_line'][key]=value
    with pytest.raises(RegulatoryIncomeSourceError):validate_retained_income(income,line,calc,period)

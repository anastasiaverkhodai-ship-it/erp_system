"""Pure checks for native ordinary-salary classification and exact signed dates."""
from datetime import date
from decimal import Decimal as D


class IncomeClassificationError(ValueError):
    pass


def native_wage_classification(calculation):
    assessment=calculation.minimum_wage_assessment
    request=assessment.get('request') if isinstance(assessment,dict) else None
    if (not isinstance(request,dict) or assessment.get('status')!='assessed'
            or request.get('manual_adjustment_category')!='ordinary_salary'
            or not isinstance(request.get('manual_adjustment_reference'),str)
            or not request['manual_adjustment_reference'].strip()):
        raise IncomeClassificationError('Ordinary salary requires its exact frozen minimum-wage category and documentary reference')
    return dict(category='ordinary_salary',reference=request['manual_adjustment_reference'])


def validate_signed_dates(line,period,contract,days):
    if (not days or len(days)>31 or any(not isinstance(day,date) for day in days)
            or any(not isinstance(amount,D) or not amount.is_finite() or amount!=amount.quantize(D('.01')) for amount in days.values())
            or sum(days.values(),D(0))!=line.amount
            or any(not max(period.start_date,contract.start_date)<=day<=min(period.end_date,contract.end_date or period.end_date)
                   or amount*line.amount<0 or (line.amount==0 and amount!=0) for day,amount in days.items())):
        raise IncomeClassificationError('Reviewed dates must preserve the exact signed earning amount and native employment month')


def validate_frozen_classification(request,review,line,calculation):
    if (request.company_id!=line.company_id or review.company_id!=request.company_id
            or review.request_id!=request.id or review.line_id!=request.line_id
            or review.reviewed_by==request.created_by
            or review.reviewed_fingerprint!=request.fingerprint
            or review.reviewed_source_sha256!=request.source_sha256
            or line.line_type!='manual_adjustment' or calculation.company_id!=line.company_id
            or calculation.id!=line.payroll_calculation_id):
        raise IncomeClassificationError('Exact independent native classification review required')
    if native_wage_classification(calculation)!=request.source_snapshot['minimum_wage_classification']:
        raise IncomeClassificationError('Frozen payroll classification changed across correction lineage')

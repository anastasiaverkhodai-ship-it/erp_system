"""Auditable source reconciliation; not approval of p28/p30 allocation.

Actual month totals and nominal replacement salaries are deliberately distinct.
No replacement wage is attributed to a historical month without a source.
"""
from datetime import date
from decimal import Decimal as D

from app.services.payroll_sick_allocation import daily_benefit, maximum_contribution_base
from app.services.payroll_sick_leave_service import PayrollSickLeaveDerivationError as Error

REPLACEMENT_METHODS = {
    'first_day_monthly_salary', 'documented_no_earnings_monthly_salary',
    'first_day_minimum_wage', 'documented_no_earnings_minimum_wage',
}
PROOF_VERSION = '1-2026-observed-months-and-separate-replacements'


def _decimal(value):
    if isinstance(value, bool):
        raise ValueError('Boolean money is invalid')
    result = D(value)
    if not result.is_finite() or result < 0:
        raise ValueError('Finite nonnegative amount required')
    return result


def _number(value):
    return format(_decimal(value).normalize(), 'f')


def _date(value):
    if isinstance(value, date):
        return value
    return date.fromisoformat(value)


def frozen_basis(basis):
    """Normalize saved monetary scales without losing source identity/dates."""
    sources = []
    for row in basis['sources']:
        if row['source_type'] == 'insurance_service_evidence':
            continue
        sources.append(dict(source_type=row['source_type'], source_id=row['source_id'],
            source_period_start=_date(row['source_period_start']).isoformat() if row.get('source_period_start') else None,
            source_period_end=_date(row['source_period_end']).isoformat() if row.get('source_period_end') else None,
            earnings_amount=_number(row['earnings_amount']), eligible_days=_number(row['eligible_days'])))
    return dict(basis_method=basis.get('basis_method', 'actual_history'),
        reference_period_start=_date(basis['reference_period_start']).isoformat() if basis.get('reference_period_start') else None,
        reference_period_end=_date(basis['reference_period_end']).isoformat() if basis.get('reference_period_end') else None,
        limit_reference_end=_date(basis.get('limit_reference_end') or basis['reference_period_end']).isoformat(),
        eligible_earnings=_number(basis['eligible_earnings']), eligible_days=_number(basis['eligible_days']), sources=sources)


def monthly_replacement_proof(*, own_basis, contract_id, other_jobs):
    """Reconcile actual months and retain nominal replacements separately.

    An average alone cannot prove p30 compliance. This proof deliberately
    makes no new allocation decision and cannot grant normative approval.
    Actual earnings retain their source months; replacement salaries have none.
    """
    try:
        jobs = [(contract_id, frozen_basis(own_basis))]
        for row in other_jobs:
            if row.get('monthly_source_basis') is None:
                raise ValueError('Retained monthly source basis required')
            job = frozen_basis(row['monthly_source_basis'])
            if (_decimal(job['eligible_earnings']) != _decimal(row['eligible_earnings'])
                    or _decimal(job['eligible_days']) != _decimal(row['eligible_days'])):
                raise ValueError('Peer average does not reconcile to monthly sources')
            jobs.append((row['contract_id'], job))
        jobs.sort(key=lambda item: item[0])
        if len({identifier for identifier, _ in jobs}) != len(jobs):
            raise ValueError('Repeated contract in replacement proof')
        actual = []
        replacements = []
        ceilings = []
        for identifier, job in jobs:
            if type(identifier) is not int or identifier <= 0 or _decimal(job['eligible_days']) <= 0:
                raise ValueError('Invalid replacement proof ownership or days')
            ceilings.append(maximum_contribution_base(_date(job['limit_reference_end'])))
            sources = job['sources']
            if not sources or len({(row['source_type'], row['source_id']) for row in sources}) != len(sources):
                raise ValueError('Missing or duplicate monthly source membership')
            if any(type(row['source_id']) is not int or row['source_id'] <= 0 for row in sources):
                raise ValueError('Actual source identity required')
            if (sum((_decimal(row['earnings_amount']) for row in sources), D(0)) != _decimal(job['eligible_earnings'])
                    or sum((_decimal(row['eligible_days']) for row in sources), D(0)) != _decimal(job['eligible_days'])):
                raise ValueError('Source totals differ from the saved average basis')
            if job['basis_method'] in REPLACEMENT_METHODS:
                nominal_sources = [row for row in sources if row['source_type'] in {
                    'replacement_salary_rate', 'replacement_minimum_wage_evidence'}]
                if (len(nominal_sources) != 1
                        or nominal_sources[0]['source_period_start'] is not None
                        or nominal_sources[0]['source_period_end'] is not None
                        or _decimal(job['eligible_days']) != D('30.44')
                        or _decimal(nominal_sources[0]['eligible_days']) != D('30.44')
                        or _decimal(nominal_sources[0]['earnings_amount']) != _decimal(job['eligible_earnings'])):
                    raise ValueError('Replacement salary must remain an undated nominal monthly source')
                nominal_source = nominal_sources[0]
                excluded_sources = [row for row in sources if row is not nominal_source]
                # Completed fully excluded months retain their original zero
                # income/day rows alongside the nominal replacement salary.
                # These are evidence of the exclusion, not salary attribution.
                if excluded_sources:
                    if not job['basis_method'].startswith('documented_no_earnings_'):
                        raise ValueError('Excluded monthly sources require a documented empty reference')
                    left, right = _date(job['reference_period_start']), _date(job['reference_period_end'])
                    for source in excluded_sources:
                        start, end = _date(source['source_period_start']), _date(source['source_period_end'])
                        if (source['source_type'] not in {'earnings_history', 'payroll_calculation'}
                                or _decimal(source['earnings_amount']) != 0
                                or _decimal(source['eligible_days']) != 0
                                or not left <= start <= end <= right
                                or start.replace(day=1) != end.replace(day=1)):
                            raise ValueError('Excluded reference source must preserve dated zero earnings and days')
                replacement = dict(contract_id=identifier, nominal_monthly_salary=job['eligible_earnings'],
                                   source_type=nominal_source['source_type'], source_id=nominal_source['source_id'])
                if excluded_sources:
                    replacement['excluded_reference_sources'] = sorted(excluded_sources,
                        key=lambda row: (row['source_period_start'], row['source_type'], row['source_id']))
                replacements.append(replacement)
                continue
            start, end = _date(job['reference_period_start']), _date(job['reference_period_end'])
            amounts = {}
            for source in sources:
                left, right = _date(source['source_period_start']), _date(source['source_period_end'])
                if not start <= left <= right <= end or left.replace(day=1) != right.replace(day=1):
                    raise ValueError('Actual monthly attribution must be explicit and inside its own period')
                month = left.replace(day=1).isoformat()
                amounts[month] = amounts.get(month, D(0)) + _decimal(source['earnings_amount'])
            actual.append((identifier, amounts))
        if not replacements:
            raise ValueError('A nominal replacement basis is required')
        nominal = sum((_decimal(row['nominal_monthly_salary']) for row in replacements), D(0))
        months = sorted({month for _, values in actual for month in values})
        rows = []
        for month in months:
            missing = [identifier for identifier, values in actual if month not in values]
            total = sum((values[month] for _, values in actual if month in values), D(0))
            maximum = maximum_contribution_base(_date(month))
            rows.append(dict(month=month, observed_actual_earnings=_number(total), maximum=_number(maximum),
                actual_jobs=[dict(contract_id=identifier, earnings=_number(values[month]))
                             for identifier, values in actual if month in values],
                actual_jobs_without_month_source=missing,
                observed_actual_comparison='ABOVE_MAXIMUM' if total>maximum else 'WITHIN_MAXIMUM'))
        return dict(version=PROOF_VERSION, approval='PENDING_INDEPENDENT_REVIEW',
            method='observed_months_with_separate_unattributed_replacement_salaries',
            scope='SOURCE_RECONCILIATION_ONLY', normative_allocation='PENDING_NORMATIVE_DECISION',
            actual_months=rows, replacement_sources=replacements, nominal_monthly_total=_number(nominal),
            minimum_known_reference_ceiling=_number(min(ceilings)))
    except (KeyError, TypeError, ValueError, ArithmeticError) as exc:
        raise Error('Unverified replacement monthly source proof: ' + str(exc)) from exc


def require_january_reference_invariance(*, amount, limited, percent=100):
    """Accept only the same daily/monthly output under both possible ceilings.

    No-reference-period January's legal reference month remains unresolved.
    Equality establishes an unaffected supported amount, not a chosen rule.
    The 31-day comparison includes continuations for the same case.
    """
    if isinstance(percent, bool) or percent not in (50, 60, 70, 100):
        raise Error('Verified statutory sick-pay percentage required')
    old_daily, old_max = daily_benefit(earnings=amount, days=D('30.44'), percent=D(percent),
                                     reference_end=date(2025, 12, 31), limited=limited)
    new_daily, new_max = daily_benefit(earnings=amount, days=D('30.44'), percent=D(percent),
                                     reference_end=date(2026, 1, 1), limited=limited)
    if old_daily != new_daily or min(old_daily * 31, old_max) != min(new_daily * 31, new_max):
        from app.services.payroll_sick_limit_review import january_review
        raise january_review(old_daily, old_max, new_daily, new_max)

"""Upper bounds for a verified case. Never select an employer priority or an unverified January rule."""
from decimal import Decimal as D, ROUND_CEILING

from app.services.payroll_sick_allocation import daily_benefit, maximum_contribution_base, money
from app.services.payroll_sick_leave_service import PayrollSickLeaveDerivationError


class SickLimitReviewRequired(PayrollSickLeaveDerivationError):
    """Only the authorised calculator receives figures. No employee or employer identifiers."""

    def __init__(self, message, **review):
        super().__init__(message)
        self.review = dict(status='BLOCKED', currency='UAH', **review)


def january_review(old_daily, old_max, new_daily, new_max):
    def alternative(month, daily, maximum):
        return dict(reference_month=month, daily=str(money(daily)), maximum=str(money(maximum)),
                    full_31_days=str(money(min(daily * 31, maximum))))
    return SickLimitReviewRequired(
        'High first-day January benefit requires verified maximum-base treatment',
        code='FIRST_DAY_JANUARY_REFERENCE',
        question='Яку межу застосувати за відсутності розрахункового періоду в січні 2026 року?',
        basis='Порядок №1266, пункти 4, 5 і 28',
        next_step='Звірте дату прийняття і стаж. Якщо вони правильні, потрібне обґрунтування вибору місяця межі.',
        comparison='Окремий розрахунок за 31 день без попереднього використання межі. Це не сума листка.',
        alternatives=[alternative('2025-12', old_daily, old_max), alternative('2026-01', new_daily, new_max)])


def payment_bound(basis, other_averages):
    """Extend the 31-day sufficient condition only when both independent bounds hold.

    Keep the raw joint daily earnings test. Bound each peer's payment by its
    full average rounded UP, even if its own service would lower the benefit.
    Use a reduced percentage only for the job whose service was verified here.
    The separate nominal and observed wage test is still required before save.
    """
    peers = list(other_averages)
    earnings, days = D(basis['eligible_earnings']), D(basis['eligible_days'])
    reference = basis['limit_reference_end']
    maximum = maximum_contribution_base(reference)
    if (days != D('30.44') or not earnings.is_finite() or earnings <= 0 or not peers
            or any(not value.is_finite() or value < 0 for value in peers)):
        raise PayrollSickLeaveDerivationError('Invalid joint salary sources')
    own = earnings / days
    combined = own + sum(peers, D(0))
    peer_bound = sum((x.quantize(D('0.01'), rounding=ROUND_CEILING) for x in peers), D(0))
    # Daily rounding happens before monthly accumulation. Even if the
    # unrounded sum fits, the actual 31 payments can exceed it by a cent.
    if combined * 31 <= maximum and (money(own) + peer_bound) * 31 <= maximum:
        return None  # Preserve the exact layout of previously supported snapshots.
    terms = basis.get('_verified_benefit')
    if not terms:
        raise PayrollSickLeaveDerivationError('Combined first-day maximum-base treatment requires independent normative review')
    percent, limited = terms
    if isinstance(percent, bool) or percent not in (50, 60, 70, 100) or type(limited) is not bool:
        raise PayrollSickLeaveDerivationError('Missing verified benefit terms')
    daily, _ = daily_benefit(earnings=earnings, days=days, percent=percent, reference_end=reference, limited=limited)
    daily_bound = min(maximum / days, money(maximum / days))
    upper = (daily + peer_bound) * 31
    if combined > daily_bound or upper > maximum:
        raise SickLimitReviewRequired(
            'Combined first-day maximum-base treatment requires independent normative review',
            code='MIXED_DAILY_OR_MONTHLY_LIMIT',
            question='Чи підтверджено розподіл заробітку та допомоги за всіма місцями роботи?',
            basis='Порядок №1266, пункти 4, 5, 28 і 30',
            next_step='Звірте довідки та оклади на дату події. За перевищення потрібен обґрунтований розподіл.',
            reference_month=reference.strftime('%Y-%m'), maximum=str(money(maximum)),
            gross_daily_limit_exceeded=combined > daily_bound, payment_upper_31_days=str(money(upper)))
    if combined * 31 <= maximum:
        return None  # The verified reduction also preserves the earlier layout.
    return dict(method='verified_own_benefit_and_full_peer_averages_v1',
                reference_month=reference.strftime('%Y-%m'), maximum=str(money(maximum)),
                service_percent=str(int(percent)), limited_service=limited,
                own_daily_benefit=str(money(daily)), other_daily_upper=str(money(peer_bound)),
                payment_upper_31_days=str(money(upper)), remaining_at_upper=str(money(maximum - upper)))

"""Cent boundaries, no authority or available cash inferred from arithmetic."""
from datetime import date
from decimal import Decimal as D

import pytest

from app.services.payroll_sick_leave_service import PayrollSickLeaveDerivationError
from app.services.payroll_sick_limit_review import SickLimitReviewRequired, payment_bound


def basis(amount, percent=100):
    return dict(eligible_earnings=D(amount), eligible_days=D('30.44'),
                limit_reference_end=date(2026, 8, 31), _verified_benefit=(D(percent), False))


def test_round_before_monthly_accumulation_can_cross_by_one_cent():
    salary, other = D('154620.00'), D('499.2090')
    assert (salary / D('30.44') + other) * 31 < D('172940')
    with pytest.raises(SickLimitReviewRequired) as error:
        payment_bound(basis(salary), [other])
    assert error.value.review['payment_upper_31_days'] == '172940.01'
    assert error.value.review['gross_daily_limit_exceeded'] is False
    assert payment_bound(basis(salary), [D('499.2000')]) is None


def test_separate_peer_rounding_and_limited_own_rate_do_not_discount_other_employers():
    result = payment_bound(basis(155244, 70), [D('199.001'), D('300.999')])
    assert result['other_daily_upper'] == '500.01'
    assert result['own_daily_benefit'] == '3570.00'
    assert result['payment_upper_31_days'] == '126170.31'
    assert result['remaining_at_upper'] == '46769.69'


@pytest.mark.parametrize('bad', [None, (True, False), (D(70), 1), (D(65), False)])
def test_missing_or_unverified_rate_cannot_expand_the_supported_range(bad):
    with pytest.raises(PayrollSickLeaveDerivationError):
        payment_bound(dict(basis(155244), _verified_benefit=bad), [D(500)])

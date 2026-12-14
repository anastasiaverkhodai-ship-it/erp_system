"""Prevent an unresolved mixed ceiling from becoming a financial commitment.

This is a release check, not an attribution rule. An undated replacement is
never posted to an earlier month. If even the upper bound fits in each
month, no order of the documented amounts can change the result. Otherwise
keep the source calculation for review and stop the financial operation.
"""
from calendar import monthrange
from datetime import date, timedelta
from decimal import Decimal as D, ROUND_HALF_UP

from sqlalchemy import select

from app.models.employment_contract import EmploymentContract
from app.models.payroll import PayrollCalculation, PayrollCalculationLine, PayrollPeriod
from app.models.payroll_insurance_evidence import PayrollInsuranceEvidence
from app.models.payroll_sick_leave import PayrollSickLeaveCalculation
from app.schemas.payroll_external_insurance_evidence import ExternalInsuranceEvidence
from app.services.payroll_sick_allocation import FIRST_DAY_VERSION, maximum_contribution_base
from app.services.payroll_sick_leave_service import (
    PayrollSickLeaveDerivationError, list_sick_leave_calculation_sources,
)
from app.services.payroll_sick_replacement_limits import REPLACEMENT_METHODS


def _check_bound(nominal, reference_end, observations):
    # The wage used for a replacement is a monthly figure, not an average
    # multiplied by 31. Do not infer the order of the jobs from their IDs.
    if not nominal.is_finite() or nominal <= 0 or nominal > maximum_contribution_base(reference_end):
        raise ValueError('Replacement salaries need a verified joint ceiling decision')
    for month, actual in observations:
        if not actual.is_finite() or actual < 0:
            raise ValueError('Invalid observed earnings for replacement release')
        if actual + nominal > maximum_contribution_base(month):
            raise ValueError(f'Mixed replacement ceiling requires independent allocation review for {month:%Y-%m}')


def _external(basis, assessment, evidence):
    from app.services.payroll_external_insurance_service import external_monthly_basis
    from app.services.payroll_external_replacement_proof import _require_independent_reference

    packet = ExternalInsuranceEvidence.model_validate(evidence.external_employment)
    saved = assessment['external_employment']
    original, = saved['monthly_basis']
    replay, = external_monthly_basis(basis, packet)

    def normalized(item):
        money = {'own_monthly_salary', 'own_daily_average', 'other_job_daily_averages', 'maximum'}
        return {k: D(v) if k in money else v for k, v in item.items()}

    if (packet.case_start != evidence.case_start or saved['packet'] != packet.model_dump(mode='json')
            or normalized(original) != normalized(replay)):
        raise ValueError('Mixed replacement differs from verified employer evidence')
    nominal = D(basis['eligible_earnings'])
    monthly = {}
    for c in packet.certificates:
        if not c.months:
            # Empty histories require a separate first-day salary and average
            # from that employer. external_monthly_basis has checked both.
            nominal += c.case_month.amount
            continue
        facts = {}
        for row in c.months:
            end = row.covered_through or row.month.replace(day=monthrange(row.month.year, row.month.month)[1])
            facts[row.month] = (end, row.contribution_bearing_earnings)
        _require_independent_reference(c.employed_from, packet.case_start, facts)
        fact = c.case_month
        if fact and fact.amount_kind == 'unclassified':
            raise ValueError('Unclassified employer amount requires documentary clarification')
        if not any(amount for _, amount in facts.values()) and c.case_average_daily:
            if not fact or fact.amount_kind != 'contractual_salary':
                raise ValueError('Positive average without earnings requires a dated replacement source')
            average = fact.amount / D('30.44')
            if c.case_average_daily not in {average.quantize(unit, rounding=ROUND_HALF_UP)
                                             for unit in (D('.01'), D('.0001'))}:
                raise ValueError('Documented replacement salary does not reconcile to the separate average')
        if fact and fact.amount_kind == 'contractual_salary':
            # Alternative source for the same job. The order-independent upper
            # bound takes the greater figure, never both for a single job.
            nominal += fact.amount
            facts = {m: (end, max(D(0), amount - fact.amount)) for m, (end, amount) in facts.items()}
        if fact and fact.amount_kind == 'accrued_salary':
            # A cumulative amount and a shorter certificate may describe the
            # same employer/month. Never sum them or accept a contradiction.
            earlier = facts.get(fact.month)
            if earlier and (earlier[0] == fact.as_of and earlier[1] != fact.amount):
                raise ValueError('Conflicting same-date other-employer wage documents')
            if earlier and ((earlier[0] < fact.as_of and earlier[1] > fact.amount)
                            or (earlier[0] > fact.as_of and earlier[1] < fact.amount)):
                raise ValueError('Conflicting cumulative other-employer wage documents')
            if not earlier or earlier[0] < fact.as_of:
                facts[fact.month] = (fact.as_of, fact.amount)
        for month, (_, amount) in facts.items():
            monthly[month] = monthly.get(month, D(0)) + amount
    _check_bound(nominal, basis['limit_reference_end'], sorted(monthly.items()))
    return packet.employment_contract_id


async def require_releasable_sick_source(db, source, *, sources=None):
    if source.rule_version != FIRST_DAY_VERSION:
        return
    from app.services.payroll_internal_sick_salary_service import validate_internal_salary_snapshot
    co, cid = source.company_id, source.employment_contract_id
    pair = (await db.execute(select(EmploymentContract, PayrollInsuranceEvidence)
        .join(PayrollInsuranceEvidence, (PayrollInsuranceEvidence.company_id == EmploymentContract.company_id)
              & (PayrollInsuranceEvidence.employee_id == EmploymentContract.employee_id))
        .where(EmploymentContract.company_id == co, EmploymentContract.id == cid,
               PayrollInsuranceEvidence.id == source.insurance_evidence_id,
               PayrollInsuranceEvidence.status == 'verified'))).one_or_none()
    if pair is None:
        raise ValueError('Missing verified replacement source for employer and employee')
    contract, evidence = pair
    stored = source.insurance_assessment or {}
    if contract.employment_kind == 'primary':
        if 'external_employment' in stored or 'internal_salary_basis' in stored:
            raise ValueError('Replacement employment kind changed after assessment')
    if sources is None:
        sources = await list_sick_leave_calculation_sources(
            db, company_id=co, sick_leave_calculation_id=source.id)
    try:
        assessment = source.insurance_assessment
        if (assessment['basis_method'] not in REPLACEMENT_METHODS
                or assessment['case_start'] != evidence.case_start.isoformat()
                or D(source.eligible_days) != D('30.44')):
            raise ValueError('Invalid retained replacement period or method')
        ref = source.reference_period_end or evidence.case_start.replace(day=1) - timedelta(days=1)
        if assessment['limit_reference_end'] != ref.isoformat():
            raise ValueError('Replacement reference month differs from source')
        basis = dict(basis_method=assessment['basis_method'], limit_reference_end=ref,
                     _verified_benefit=(source.benefit_percent, source.limited_service_rule_applied),
                     eligible_earnings=source.eligible_earnings, eligible_days=source.eligible_days,
                     reference_period_start=source.reference_period_start,
                     reference_period_end=source.reference_period_end,
                     sources=[{k: getattr(row, k) for k in ('source_type', 'source_id', 'source_period_start',
                              'source_period_end', 'earnings_amount', 'eligible_days')} for row in sources])
        if contract.employment_kind == 'external_secondary':
            if _external(basis, assessment, evidence) != cid:
                raise ValueError('External replacement contract mismatch')
        elif contract.employment_kind == 'internal_secondary':
            snapshot = validate_internal_salary_snapshot(assessment['internal_salary_basis'],
                basis=basis, contract_id=cid, case_start=evidence.case_start)
            proof = snapshot['monthly_source_proof']
            observations = [(date.fromisoformat(m['month']), D(m['observed_actual_earnings']))
                            for m in proof['actual_months']]
            _check_bound(D(proof['nominal_monthly_total']), ref, observations)
        elif contract.employment_kind != 'primary':
            raise ValueError('Unverified employment kind for replacement release')
        from app.services.payroll_sick_joint_control import require_joint_replacement_schedule
        await require_joint_replacement_schedule(db, source, evidence, basis)
    except (PayrollSickLeaveDerivationError, TypeError, KeyError, AttributeError, ArithmeticError) as exc:
        raise ValueError('Missing or inconsistent mixed replacement evidence') from exc


async def require_releasable_sick_payment(db, company_id, calculation_id, error_type):
    if calculation_id is None:
        return
    from app.services.payroll_sick_accounting_service import sick_funding_for_calculation
    replacement = await db.scalar(select(PayrollSickLeaveCalculation.id).join(PayrollCalculationLine,
        (PayrollCalculationLine.source_sick_leave_calculation_id == PayrollSickLeaveCalculation.id)
        & (PayrollCalculationLine.company_id == PayrollSickLeaveCalculation.company_id))
        .where(PayrollCalculationLine.company_id == company_id,
               PayrollCalculationLine.payroll_calculation_id == calculation_id,
               PayrollCalculationLine.line_type == 'sick_pay',
               PayrollSickLeaveCalculation.rule_version == FIRST_DAY_VERSION).limit(1))
    if replacement is None:
        return
    pair = (await db.execute(select(PayrollCalculation, PayrollPeriod)
        .join(PayrollPeriod, (PayrollPeriod.id == PayrollCalculation.payroll_period_id)
              & (PayrollPeriod.company_id == PayrollCalculation.company_id))
        .where(PayrollCalculation.id == calculation_id,
               PayrollCalculation.company_id == company_id))).one_or_none()
    if pair is None:
        raise error_type('Missing payroll period for replacement payment')
    try:
        await sick_funding_for_calculation(db, company_id=company_id, calculation=pair[0],
                                           period=pair[1], new_commitment=True)
    except ValueError as exc:
        raise error_type(str(exc)) from exc

"""Native earning evidence for the internal 4DF code-101 candidate.

This verifies retained wage/absence facts, not a normative mapping approval.
It deliberately does not resolve a new PSP claim or reclassify severance.
The caller still proves complete current company/month membership and paid
income separately; dated earnings are not a substitute for payment evidence.
"""
from datetime import date
from decimal import Decimal as D

from sqlalchemy import select

from app.models.employment_contract import EmploymentContract
from app.models.leave_request import LeaveRequest, PAID_VACATION_TYPES
from app.models.payroll import PayrollCalculationLine as Line
from app.services.payroll_dated_income_days import income_days
from app.services.payroll_income_classification_service import approved_income_classification
from app.services.payroll_tax_policy_correction_source import canonical, snapshot_row, source_hash


class RegulatoryIncomeSourceError(ValueError):
    pass


KINDS = {
    'salary': 'salary', 'supplement': 'salary', 'minimum_wage': 'salary',
    'leave_compensation': 'salary', 'manual_adjustment': 'salary',
    'vacation_pay': 'leave', 'sick_pay': 'sick',
}
SOURCES = {
    'wage': 'https://svp.tax.gov.ua/media-ark/news-ark/1046887.html',
    'sick': 'https://zir.tax.gov.ua/main/bz/view/?id=44685&src=ques',
    'retained_wage': 'https://svp.tax.gov.ua/media-ark/news-ark/print-1040423.html',
}


def _typed_source_equal(retained, native, *, numeric_fields):
    """Only known SQL Numeric columns compare decimal value across ORM reload.

    A retained JSON integer 10 and a database Decimal('10.0000') denote the
    same quantity. IDs, dates, types, key membership and original hashes remain
    exact; bool/float/nonfinite values are never accepted as numeric evidence.
    """
    if not isinstance(retained, dict) or set(retained) != set(native):
        return False
    for key, current in native.items():
        old = retained[key]
        if key in numeric_fields:
            if type(old) not in (str, int, D) or type(current) not in (str, int, D):
                return False
            try:
                left, right = D(old), D(current)
            except (ValueError, ArithmeticError):
                return False
            if not left.is_finite() or not right.is_finite() or left != right:
                return False
        elif type(old) is not type(current) or old != current:
            return False
    return True


def validate_retained_income(income, line, calculation, period):
    """Reject partial, replayed, relabelled or differently dated source lines."""
    kind = KINDS.get(line.line_type)
    if kind is None:
        raise RegulatoryIncomeSourceError('Earning has no supported source-specific 4DF income classification')
    proof = income.get('source_proof', {})
    expected = canonical(dict(payroll_calculation_line_id=line.id,
        calculation_id=calculation.id, source_effective_from=line.source_effective_from,
        source_effective_to=line.source_effective_to, income_month=period.start_date,
        amount=line.amount, classification=kind))
    if (not set(expected).issubset(income)
            or not _typed_source_equal({key:income[key] for key in expected}, expected, numeric_fields={'amount'})
            or not _typed_source_equal(proof.get('earning_line'), canonical(snapshot_row(line)),
                numeric_fields={'quantity','rate','amount'})
            or proof.get('calculation_id') != calculation.id
            or proof.get('correction_basis_sha256') != source_hash(calculation.minimum_wage_assessment)
            or proof.get('schema') != ('payroll-psp-income-source-v2'
                if line.line_type == 'manual_adjustment' else 'payroll-psp-income-source-v1')):
        raise RegulatoryIncomeSourceError('Retained income classification differs from its native earning source')
    if line.line_type != 'manual_adjustment' and line.amount < 0:
        raise RegulatoryIncomeSourceError('Signed earning requires an independently reviewed classification')


def validate_earned_days(days, *, line, period, contract):
    """Only verified dates, including signed ordinary-wage corrections."""
    if (not days or any(type(day) is not date or day < period.start_date
            or day > period.end_date or day < contract.start_date
            or contract.end_date is not None and day > contract.end_date
            for day in days)
            or any(not amount.is_finite() or amount != amount.quantize(D('.01')) for amount in days.values())
            or sum(days.values(), D(0)) != line.amount
            or any((amount < 0 if line.amount > 0 else amount > 0 if line.amount < 0 else amount != 0)
                for amount in days.values())):
        raise RegulatoryIncomeSourceError('Native earned dates or amounts do not match the retained payroll month')
    return canonical([dict(earned_on=day, amount=amount) for day, amount in sorted(days.items())])


async def _absence_source(db, *, company_id, calculation, line):
    if line.line_type == 'vacation_pay':
        from app.models.payroll_vacation import PayrollVacationCalculation as Source
        identifier = line.source_vacation_calculation_id
    else:
        from app.models.payroll_sick_leave import PayrollSickLeaveCalculation as Source
        identifier = line.source_sick_leave_calculation_id
    source = await db.scalar(select(Source).where(Source.company_id == company_id,
        Source.id == identifier).execution_options(populate_existing=True))
    leave = await db.get(LeaveRequest, source.leave_request_id, populate_existing=True) if source else None
    if (source is None or leave is None or source.employment_contract_id != calculation.employment_contract_id
            or leave.company_id != company_id or leave.employment_contract_id != calculation.employment_contract_id
            or leave.status != 'approved'):
        raise RegulatoryIncomeSourceError('Approved native absence source ownership is required')
    if line.line_type == 'vacation_pay':
        if leave.leave_type not in PAID_VACATION_TYPES:
            raise RegulatoryIncomeSourceError('Native paid-vacation source type required')
        from app.services.payroll_leave_correction_sources import calculation_leave_snapshot, vacation_snapshot
        applicable = await calculation_leave_snapshot(db, company_id=company_id, calculation_id=calculation.id,
            target_kind='vacation', target_id=source.id) or vacation_snapshot(source, leave)
        extra = dict(applicable_leave_snapshot=applicable,
            applicable_leave_source_sha256=source_hash(applicable))
    else:
        from app.services.payroll_sick_child_care_service import CHILD_CARE_CASE_CODES
        if leave.leave_type != 'sick' or source.benefit_case_code not in {
                'ORDINARY_TEMPORARY_INCAPACITY', *CHILD_CARE_CASE_CODES.values()}:
            raise RegulatoryIncomeSourceError('Only proven temporary-incapacity employee income has code-101 candidate support')
        extra = dict(benefit_case_code=source.benefit_case_code, source_revision=source.revision)
    # Native IDs resolve immutable calculation evidence; no medical bytes,
    # diagnoses or unrelated private source metadata are copied into a report.
    return dict(native_source_id=source.id, native_leave_request_id=leave.id,
        **extra)


async def _compensation_source(db, *, company_id, calculation, line, contract):
    from app.models.payroll_leave_compensation import PayrollLeaveCompensation as Source, PayrollLeaveCompensationLine
    from app.models.payroll_leave_correction import PayrollLeaveCompensationExtraSource
    from app.models.employment_event import EmploymentEvent
    model, identifier = (PayrollLeaveCompensationLine, line.source_leave_compensation_line_id)
    if identifier is None:
        model, identifier = PayrollLeaveCompensationExtraSource, line.source_leave_compensation_extra_id
    part = await db.get(model, identifier, populate_existing=True) if identifier else None
    source = await db.get(Source, part.compensation_id, populate_existing=True) if part else None
    event = await db.get(EmploymentEvent, source.termination_event_id, populate_existing=True) if source else None
    if (source is None or source.company_id != company_id or part.company_id != company_id
            or source.employment_contract_id != calculation.employment_contract_id
            or event is None or event.company_id != company_id
            or event.employment_contract_id != calculation.employment_contract_id
            or event.event_type != 'termination' or source.compensation_date != event.effective_date
            or contract.end_date != event.effective_date):
        raise RegulatoryIncomeSourceError('Code-101 compensation requires native accrual at termination; later accrual needs another classification')
    return dict(native_source_id=source.id, native_source_part_id=part.id,
        termination_event_id=event.id, compensation_date=source.compensation_date)


async def verify_native_4df_income_bindings(db, *, company_id, period, calculations, decision):
    """Return exact per-line proof for the complete retained employee decision."""
    if (decision is None or decision.company_id != company_id or decision.payroll_period_id != period.id
            or decision.income_month != period.start_date
            or decision.source_scope_sha256 != source_hash(decision.source_snapshot)
            or decision.decision_sha256 != source_hash(decision.decision)
            or sorted(decision.source_snapshot.get('calculation_ids', [])) != sorted(calc.id for calc in calculations)):
        raise RegulatoryIncomeSourceError('Complete native employee-month decision is required')
    incomes = decision.source_snapshot.get('incomes', [])
    retained = {row['payroll_calculation_line_id']: row for row in incomes}
    if len(retained) != len(incomes):
        raise RegulatoryIncomeSourceError('Duplicate retained income members')
    bindings, seen = [], set()
    for calculation in sorted(calculations, key=lambda row: row.id):
        contract = await db.get(EmploymentContract, calculation.employment_contract_id, populate_existing=True)
        if (calculation.company_id != company_id or calculation.payroll_period_id != period.id
                or contract is None or contract.company_id != company_id
                or contract.employee_id != decision.employee_id or contract.contract_type not in {'standard','employment'}
                or contract.employment_kind not in {'primary', 'internal_secondary', 'external_secondary'}):
            raise RegulatoryIncomeSourceError('Native wage calculation ownership or employment scope differs')
        lines = list((await db.scalars(select(Line).where(Line.company_id == company_id,
            Line.payroll_calculation_id == calculation.id).order_by(Line.line_no)
            .execution_options(populate_existing=True))).all())
        if not lines or sum((line.amount for line in lines), D(0)) != calculation.gross_amount:
            raise RegulatoryIncomeSourceError('Complete nonempty earning sources must reconcile to payroll gross')
        for line in lines:
            if line.id not in retained or line.id in seen:
                raise RegulatoryIncomeSourceError('Retained decision omits or repeats native earnings')
            seen.add(line.id)
            income = retained[line.id]
            validate_retained_income(income, line, calculation, period)
            details, days, authority = {}, None, SOURCES['wage']
            if line.line_type == 'manual_adjustment':
                days, review_proof = await approved_income_classification(db, company_id=company_id, line=line)
                if canonical(review_proof) != income['source_proof'].get('classification_proof'):
                    raise RegulatoryIncomeSourceError('Retained manual income differs from its independent native classification')
                details = dict(classification_request_id=review_proof['request']['id'],
                    classification_review_id=review_proof['review']['id'],
                    classification_proof_sha256=source_hash(review_proof),
                    classification_lineage_ids=review_proof['lineage_ids'])
            elif line.line_type in {'vacation_pay', 'sick_pay'}:
                details = await _absence_source(db, company_id=company_id, calculation=calculation, line=line)
                days = await income_days(db, company_id=company_id, calculation=calculation, line=line, period=period)
                authority = SOURCES['sick' if line.line_type == 'sick_pay' else 'retained_wage']
            elif line.line_type == 'leave_compensation':
                details = await _compensation_source(db, company_id=company_id,
                    calculation=calculation, line=line, contract=contract)
                days = await income_days(db, company_id=company_id, calculation=calculation, line=line, period=period)
            dated = validate_earned_days(days, line=line, period=period, contract=contract) if days is not None else None
            bindings.append(dict(payroll_calculation_id=calculation.id, payroll_calculation_line_id=line.id,
                line_type=line.line_type, amount=line.amount, native_psp_classification=income['classification'],
                retained_income_sha256=source_hash(income), native_source=details,
                earned_days=dated, candidate_income_code='101', source_url=authority,
                status='NATIVE_FACTS_VERIFIED_MAPPING_PENDING', statutory_mapping_approved=False))
    if seen != set(retained):
        raise RegulatoryIncomeSourceError('Retained decision contains earnings outside the complete native scope')
    return canonical(bindings)

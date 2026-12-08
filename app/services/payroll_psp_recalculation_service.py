"""Atomic PSP-only batch using existing reviewed employee-month corrections.

Scratch integration candidate. The real additive SQL complete-batch guard is
required before exposing these routes. No policy values are invented or edited.
"""
from calendar import monthrange
from datetime import date
from types import SimpleNamespace
from sqlalchemy import select

from app.models.employment_contract import EmploymentContract as Contract
from app.models.payroll import PayrollCalculation as Calculation, PayrollPeriod as Period
from app.models.payroll_psp import PayrollPSPClaim as Claim, PayrollPSPClaimReview as ClaimReview
from app.models.payroll_tax_policy_correction import PayrollTaxPolicyCorrectionRequest as Request, PayrollTaxPolicyCorrectionReview as Review
from app.models.payroll_sick_correction_application import PayrollSickCorrectionApplication as Application
from app.services.payroll_mutation_guard import serialized_payroll_mutation
from app.services.payroll_revision_service import current_calculation_filter
from app.services.payroll_tax_policy_correction_source import (
    TaxPolicyCorrectionError as Error, capture_tax_policy_correction_source, source_hash,
)
from app.schemas.payroll_psp_recalculation import PSPRecalculationCreate, PSPRecalculationBasis
from app.schemas.payroll_tax_policy_correction import TaxPolicyCorrectionCreate


def month_end(month):
    return date(month.year, month.month, monthrange(month.year, month.month)[1])


def expected_income_months(contracts, *, tax_year, through_month):
    """Complete calendar membership, including employed months with zero pay."""
    return [date(tax_year, number, 1) for number in range(1, through_month.month + 1)
        if any(row.status != 'cancelled' and row.start_date <= month_end(date(tax_year, number, 1))
            and (row.end_date is None or row.end_date >= date(tax_year, number, 1)) for row in contracts)]


def require_calendar_membership(contracts, periods, command):
    wanted = expected_income_months(contracts, tax_year=command.trigger.tax_year,
                                   through_month=command.trigger.through_month)
    actual = [row.start_date for row in periods]
    if (not wanted or len(actual) != len(set(actual)) or sorted(actual) != wanted
            or any(row.end_date != month_end(row.start_date) for row in periods)
            or sorted(row.id for row in periods) != command.trigger.payroll_period_ids):
        raise Error('Recalculation must include every employed calendar month through its trigger')


def child_request_key(command, period_id):
    return f'{command.request_key}:psp:{period_id}'


def allows_final_month_before_end(data, period, contracts):
    basis = getattr(data, 'recalculation_basis', None)
    if basis is None or basis.command.trigger.kind != 'termination':
        return False
    end = basis.trigger_date
    native = next((row for row in contracts
                   if row.id == basis.command.trigger.employment_contract_id), None)
    return bool(native is not None and native.status == 'ended' and native.end_date == end
        and period.start_date <= end <= period.end_date and data.correction_date >= end
        and all(row.status == 'ended' and row.end_date <= end for row in contracts))


async def native_scope(db, *, company_id, command):
    contracts = list((await db.scalars(select(Contract).where(Contract.company_id == company_id,
        Contract.employee_id == command.employee_id, Contract.status != 'cancelled')
        .order_by(Contract.id))).all())
    periods = list((await db.scalars(select(Period).where(Period.company_id == company_id,
        Period.start_date >= date(command.trigger.tax_year, 1, 1),
        Period.start_date <= command.trigger.through_month).order_by(Period.start_date, Period.id))).all())
    expected = expected_income_months(contracts, tax_year=command.trigger.tax_year,
                                     through_month=command.trigger.through_month)
    periods = [row for row in periods if row.start_date in expected]
    require_calendar_membership(contracts, periods, command)
    return contracts, periods


async def trigger_date(db, *, company_id, command, contracts):
    trigger = command.trigger
    if trigger.kind == 'annual':
        return date(trigger.tax_year, 12, 31)
    if trigger.kind == 'termination':
        ended = next((row for row in contracts if row.id == trigger.employment_contract_id), None)
        if (ended is None or ended.status != 'ended' or ended.end_date is None
                or ended.end_date.replace(day=1) != trigger.through_month):
            raise Error('Termination recalculation requires the exact native ended contract')
        if any(row.start_date <= ended.end_date and (row.end_date is None or row.end_date > ended.end_date)
               for row in contracts):
            raise Error('Final employee settlement requires all simultaneous employments to have ended')
        return ended.end_date
    from app.services.payroll_psp_claim_service import _latest_approved, _claim_source
    approved = await _latest_approved(db, company_id=company_id, employee_id=command.employee_id)
    if approved is None or approved.id != trigger.claim_id:
        raise Error('Recalculation must reference the latest approved native claim')
    row, data, documents, _ = await _claim_source(db, company_id=company_id, claim_id=approved.id)
    if trigger.kind == 'employer_change':
        from app.services.payroll_psp_proof import reviewed_withdrawal_effective_month
        effective = reviewed_withdrawal_effective_month(data, documents)
        previous = date(effective.year - (effective.month == 1), 12 if effective.month == 1 else effective.month - 1, 1)
        if previous != trigger.through_month:
            raise Error('Change-of-employer recalculation ends with the last month of PSP use')
    return row.received_on


async def capture_batch(db, *, company_id, command):
    contracts, periods = await native_scope(db, company_id=company_id, command=command)
    evidence_date = await trigger_date(db, company_id=company_id, command=command, contracts=contracts)
    if evidence_date > command.correction_date:
        raise Error('Recalculation trigger cannot occur after its correction date')
    captured = {}
    contract_ids = [row.id for row in contracts]
    changed = False
    for period in periods:
        anchor = await db.scalar(select(Calculation).where(Calculation.company_id == company_id,
            Calculation.payroll_period_id == period.id, Calculation.employment_contract_id.in_(contract_ids),
            current_calculation_filter()).order_by(Calculation.id).limit(1))
        if anchor is None:
            raise Error('Save complete employee payroll and statutory results for every required month first')
        seed = SimpleNamespace(calculation_id=anchor.id, correction_date=command.correction_date,
            evidence_date=evidence_date, recalculation_basis=SimpleNamespace(command=command, trigger_date=evidence_date))
        _, _, _, snapshot = await capture_tax_policy_correction_source(db, company_id=company_id, data=seed)
        if snapshot['employee_id'] != command.employee_id:
            raise Error('Recalculation source employee differs')
        if command.trigger.kind == 'claim_revision':
            if snapshot['psp_claim_context']['anchor_id'] != command.trigger.claim_id:
                raise Error('PSP correction source does not prove its latest claim')
            for calc in snapshot['calculations']:
                prior = calc.get('psp_decision')
                if prior is None or prior['source_snapshot'].get('claim') != snapshot['psp_claim_context']:
                    changed = True
        captured[period.id] = (anchor.id, snapshot)
    if command.trigger.kind == 'claim_revision' and not changed:
        raise Error('Claim revision recalculation requires a genuinely changed approved claim context')
    basis = PSPRecalculationBasis(command=command, trigger_date=evidence_date, members=[
        dict(payroll_period_id=identifier, calculation_ids=value[1]['calculation_ids'],
             source_sha256=source_hash(value[1])) for identifier, value in sorted(captured.items())])
    return basis, captured


async def validate_psp_recalculation_member(db, *, company_id, data, snapshot):
    """Required hook in BOTH ordinary request/apply before any mutation.

    The complete-batch SQL guard still prevents a caller committing just one
    member through the existing monthly API. This hook never trusts a trigger
    merely because its fields are well typed.
    """
    if data.recalculation_basis is None:
        return
    basis = data.recalculation_basis
    contracts, _ = await native_scope(db, company_id=company_id, command=basis.command)
    actual_date = await trigger_date(db, company_id=company_id, command=basis.command, contracts=contracts)
    if actual_date != basis.trigger_date:
        raise Error('Recalculation basis differs from actual native trigger facts')
    validate_member_payload(data, snapshot)


def validate_member_payload(data, snapshot):
    basis = data.recalculation_basis
    if basis is None:
        return
    command = basis.command
    member = next((item for item in basis.members if item.payroll_period_id == snapshot['payroll_period_id']), None)
    if (snapshot['employee_id'] != command.employee_id or member is None
            or snapshot['calculation_ids'] != member.calculation_ids
            or source_hash(snapshot) != member.source_sha256
            or data.calculation_id != min(member.calculation_ids)
            or data.request_key != child_request_key(command, member.payroll_period_id)
            or data.evidence_reference != f'PCU169:{command.trigger.kind}:{command.request_key}'
            or data.changes.profiles or data.changes.rules):
        raise Error('PSP recalculation member differs from the exact complete reviewed source batch')


async def stored_batch(db, *, company_id, command):
    keys = [child_request_key(command, identifier) for identifier in command.trigger.payroll_period_ids]
    rows = list((await db.scalars(select(Request).where(Request.company_id == company_id,
        Request.request_key.in_(keys)).order_by(Request.payroll_period_id))).all())
    if not rows:
        return []
    if len(rows) != len(keys):
        raise Error('PSP recalculation batch is incomplete')
    expected_basis = None
    for row in rows:
        data = TaxPolicyCorrectionCreate.model_validate(row.payload)
        if data.recalculation_basis is None or data.recalculation_basis.command != command:
            raise Error('PSP recalculation request key contains another command')
        basis_json = data.recalculation_basis.model_dump(mode='json')
        if expected_basis is None:
            expected_basis = basis_json
        if (basis_json != expected_basis or source_hash(row.payload) != row.fingerprint
                or source_hash(row.source_snapshot) != row.source_sha256
                or row.employee_id != command.employee_id
                or row.payroll_period_id != row.source_snapshot['payroll_period_id']
                or row.calculation_id != data.calculation_id):
            raise Error('PSP recalculation batch fingerprints differ')
        validate_member_payload(data, row.source_snapshot)
    return rows


@serialized_payroll_mutation(Error)
async def request_psp_recalculation(db, *, company_id, data, actor_id):
    command = PSPRecalculationCreate.model_validate(data)
    existing = await stored_batch(db, company_id=company_id, command=command)
    if existing:
        return existing
    basis, captured = await capture_batch(db, company_id=company_id, command=command)
    from app.services.payroll_tax_policy_correction_service import request_tax_policy_correction
    rows = []
    async with db.begin_nested():
        for identifier, (anchor_id, _) in sorted(captured.items()):
            child = TaxPolicyCorrectionCreate(calculation_id=anchor_id,
                request_key=child_request_key(command, identifier), reason=command.reason,
                correction_date=command.correction_date, evidence_date=basis.trigger_date,
                evidence_reference=f'PCU169:{command.trigger.kind}:{command.request_key}',
                changes=dict(profiles=[], rules=[]), recalculation_basis=basis)
            rows.append(await request_tax_policy_correction(db, company_id=company_id, data=child, actor_id=actor_id))
    return rows


@serialized_payroll_mutation(Error)
async def apply_psp_recalculation(db, *, company_id, anchor_request_id, actor_id):
    anchor = await db.scalar(select(Request).where(Request.company_id == company_id, Request.id == anchor_request_id))
    if anchor is None:
        raise Error('PSP recalculation request not found')
    data = TaxPolicyCorrectionCreate.model_validate(anchor.payload)
    if data.recalculation_basis is None:
        raise Error('Dedicated PSP route requires a documented recalculation basis')
    command = data.recalculation_basis.command
    rows = await stored_batch(db, company_id=company_id, command=command)
    reviews = list((await db.scalars(select(Review).where(Review.company_id == company_id,
        Review.request_id.in_([row.id for row in rows])))).all())
    if reviews:
        by_id = {row.id: row for row in rows}
        if (len(reviews) != len(rows) or any(row.reviewed_by != actor_id
                or row.reviewed_fingerprint != by_id[row.request_id].fingerprint
                or row.reviewed_source_sha256 != by_id[row.request_id].source_sha256 for row in reviews)):
            raise Error('PSP batch cannot be partly applied or reassigned to another reviewer')
        applications = list((await db.scalars(select(Application).where(Application.company_id == company_id,
            Application.id.in_([row.application_id for row in reviews])).order_by(Application.id))).all())
        if len(applications) != len(rows):
            raise Error('PSP recalculation batch is missing an application')
        return applications
    if any(row.created_by == actor_id for row in rows):
        raise Error('Independent reviewer required for the complete PSP recalculation batch')
    # This full preflight occurs before any month changes current revisions.
    basis, captured = await capture_batch(db, company_id=company_id, command=command)
    if basis != data.recalculation_basis:
        raise Error('Employee months, payroll, documentary facts or payments changed since the request')
    for row in rows:
        if row.source_snapshot != captured[row.payroll_period_id][1]:
            raise Error('A required month changed before batch review')
    from app.services.payroll_tax_policy_correction_service import apply_tax_policy_correction
    results = []
    async with db.begin_nested():
        for row in rows:
            results.append(await apply_tax_policy_correction(db, company_id=company_id,
                request_id=row.id, actor_id=actor_id))
    return results

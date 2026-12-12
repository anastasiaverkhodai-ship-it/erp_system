"""Calculation-bound, independently reviewed historical tax-policy contexts.

This module never commits. Scoped rows are native policy versions, visible only
through a reviewed calculation binding. Ordinary policy creation stays separate.
"""
from datetime import timedelta
from sqlalchemy import select, or_
from app.models.employment_contract import EmploymentContract
from app.models.payroll import PayrollCalculation, PayrollPeriod
from app.models.payroll_correction import PayrollCorrection
from app.models.payroll_sick_correction_application import PayrollSickCorrectionApplication
from app.models.payroll_tax import PayrollEmployeeTaxProfile, PayrollStatutoryBaseRule
from app.models.payroll_tax_policy_correction import (
    PayrollTaxPolicyCorrectionRequest as Request,
    PayrollTaxPolicyCorrectionReview as Review,
    PayrollCalculationTaxPolicyBinding as Binding,
)
from app.schemas.payroll_tax_policy_correction import TaxPolicyCorrectionCreate
from app.services.payroll_tax_evidence_binding_service import require_evidence_window


class TaxPolicyCorrectionContextError(ValueError):
    pass


Error = TaxPolicyCorrectionContextError


def _component(value):
    return getattr(value, 'value', value)


def _active(row, day):
    return row.effective_from <= day and (row.effective_to is None or day <= row.effective_to)


def _selector(rule):
    return (rule.component, rule.employment_kind, rule.tax_profile_category)


async def _reviewed_scope(db, company_id, scope_id):
    request = await db.scalar(select(Request).where(Request.company_id == company_id, Request.id == scope_id))
    review = await db.scalar(select(Review).where(Review.company_id == company_id, Review.request_id == scope_id))
    application = None if review is None else await db.scalar(select(PayrollSickCorrectionApplication).where(
        PayrollSickCorrectionApplication.company_id == company_id,
        PayrollSickCorrectionApplication.id == review.application_id))
    if (request is None or review is None or application is None
            or application.source_kind != 'tax_policy'
            or review.reviewed_by == request.created_by
            or application.created_by != request.created_by
            or review.reviewed_fingerprint != request.fingerprint
            or review.reviewed_source_sha256 != request.source_sha256):
        raise Error('Tax-policy scope requires matching independent application review')
    return request, review, application


async def _scope_chain(db, company_id, scope_id):
    result = []
    seen = set()
    while scope_id is not None:
        if scope_id in seen:
            raise Error('Cyclic tax-policy correction scope')
        seen.add(scope_id)
        request, _, _ = await _reviewed_scope(db, company_id, scope_id)
        if result and (request.employee_id != result[0].employee_id
                       or request.payroll_period_id != result[0].payroll_period_id):
            raise Error('Tax-policy parent scope belongs to another employee month')
        result.append(request)
        scope_id = request.parent_scope_id
    return result


async def _calculation(db, company_id, calculation_id):
    calc = await db.scalar(select(PayrollCalculation).where(
        PayrollCalculation.company_id == company_id, PayrollCalculation.id == calculation_id))
    if calc is None:
        raise Error('Tax-policy calculation not found in company')
    return calc


async def _require_calculation_scope(db, company_id, calculation, scope):
    contract = await db.scalar(select(EmploymentContract).where(
        EmploymentContract.company_id == company_id,
        EmploymentContract.id == calculation.employment_contract_id))
    if (contract is None or contract.employee_id != scope.employee_id
            or calculation.payroll_period_id != scope.payroll_period_id):
        raise Error('Tax-policy binding belongs to another employee month')
    return contract


async def _require_lineage(db, company_id, original, replacement):
    edge = await db.scalar(select(PayrollCorrection.id).where(
        PayrollCorrection.company_id == company_id,
        PayrollCorrection.original_payroll_calculation_id == original.id,
        PayrollCorrection.replacement_payroll_calculation_id == replacement.id))
    if (edge is None or replacement.revision != original.revision + 1
            or any(getattr(original, field) != getattr(replacement, field)
                   for field in ('payroll_period_id', 'payroll_input_id', 'employment_contract_id', 'currency_code'))):
        raise Error('Tax-policy binding requires exact payroll correction lineage')


async def _require_binding_origin(db, company_id, calculation, scope, application):
    link = await db.scalar(select(PayrollCorrection).where(
        PayrollCorrection.company_id == company_id,
        PayrollCorrection.replacement_payroll_calculation_id == calculation.id))
    if link is None:
        from app.services.payroll_employment_expansion_service import require_reviewed_fresh_tax_scope_origin
        if await require_reviewed_fresh_tax_scope_origin(db, company_id=company_id, calculation=calculation, scope=scope):
            return
        raise Error('Tax-policy binding requires a replacement calculation')
    original = await _calculation(db, company_id, link.original_payroll_calculation_id)
    await _require_lineage(db, company_id, original, calculation)
    if calculation.id in application.payroll_calculation_ids:
        if original.id not in scope.source_snapshot.get('calculation_ids', []):
            raise Error('Tax-policy replacement is outside reviewed source membership')
    else:
        inherited = await db.scalar(select(Binding).where(Binding.company_id == company_id,
            Binding.calculation_id == original.id, Binding.scope_id == scope.id))
        if inherited is None:
            raise Error('Tax-policy scope was not inherited from the preceding revision')


async def calculation_tax_policy_scope(db, *, company_id, calculation_id):
    binding = await db.scalar(select(Binding).where(
        Binding.company_id == company_id, Binding.calculation_id == calculation_id))
    if binding is None:
        return None
    scope, _, application = await _reviewed_scope(db, company_id, binding.scope_id)
    calculation = await _calculation(db, company_id, calculation_id)
    await _require_calculation_scope(db, company_id, calculation, scope)
    await _require_binding_origin(db, company_id, calculation, scope, application)
    return scope


async def bind_calculation_tax_policy_scope(db, *, company_id, calculation_id, scope_id):
    scope, _, application = await _reviewed_scope(db, company_id, scope_id)
    calculation = await _calculation(db, company_id, calculation_id)
    await _require_calculation_scope(db, company_id, calculation, scope)
    await _require_binding_origin(db, company_id, calculation, scope, application)
    existing = await db.scalar(select(Binding).where(
        Binding.company_id == company_id, Binding.calculation_id == calculation_id))
    if existing is not None:
        if existing.scope_id != scope_id:
            raise Error('A payroll calculation cannot be rebound to another tax-policy scope')
        return existing
    row = Binding(company_id=company_id, calculation_id=calculation_id, scope_id=scope_id)
    db.add(row)
    await db.flush()
    return row


async def inherit_calculation_tax_policy_binding(
    db, *, company_id, original_calculation_id, replacement_calculation_id,
):
    scope = await calculation_tax_policy_scope(
        db, company_id=company_id, calculation_id=original_calculation_id)
    if scope is None:
        return None
    original = await _calculation(db, company_id, original_calculation_id)
    replacement = await _calculation(db, company_id, replacement_calculation_id)
    await _require_lineage(db, company_id, original, replacement)
    return await bind_calculation_tax_policy_scope(
        db, company_id=company_id, calculation_id=replacement.id, scope_id=scope.id)


async def _profile_in_chain(db, company_id, chain, contract_id, day, *, ordinary=False):
    scopes = [request.id for request in chain] + ([None] if ordinary else [])
    for scope_id in scopes:
        rows = list((await db.scalars(select(PayrollEmployeeTaxProfile).where(
            PayrollEmployeeTaxProfile.company_id == company_id,
            PayrollEmployeeTaxProfile.employment_contract_id == contract_id,
            PayrollEmployeeTaxProfile.correction_scope_id == scope_id))).all())
        matching = [row for row in rows if _active(row, day)]
        if len(matching) > 1:
            raise Error('Overlapping tax profiles within one correction scope')
        if matching:
            return matching[0]
    return None


async def scoped_tax_profile(db, *, company_id, calculation_id, employee_id,
                             employment_contract_id, effective_date):
    scope = await calculation_tax_policy_scope(db, company_id=company_id, calculation_id=calculation_id)
    if scope is None:
        return None
    calc = await _calculation(db, company_id, calculation_id)
    if scope.employee_id != employee_id or calc.employment_contract_id != employment_contract_id:
        raise Error('Tax-profile resolver scope ownership mismatch')
    chain = await _scope_chain(db, company_id, scope.id)
    return await _profile_in_chain(db, company_id, chain, employment_contract_id, effective_date)


async def _rules_in_chain(db, company_id, chain, day, *, ordinary=False):
    selected = {}
    scopes = [request.id for request in chain] + ([None] if ordinary else [])
    for scope_id in scopes:
        rows = list((await db.scalars(select(PayrollStatutoryBaseRule).where(
            PayrollStatutoryBaseRule.company_id == company_id,
            PayrollStatutoryBaseRule.correction_scope_id == scope_id))).all())
        current = {}
        for row in rows:
            if not _active(row, day):
                continue
            key = _selector(row)
            if key in current:
                raise Error('Overlapping tax-base selectors within one correction scope')
            current[key] = row
        for key, row in current.items():
            selected.setdefault(key, row)
    return selected


async def scoped_tax_base_rules(db, *, company_id, calculation_id, component,
                                employment_kind, tax_profile_category, effective_date):
    scope = await calculation_tax_policy_scope(db, company_id=company_id, calculation_id=calculation_id)
    if scope is None:
        return []
    calc = await _calculation(db, company_id, calculation_id)
    contract = await _require_calculation_scope(db, company_id, calc, scope)
    if contract.employment_kind != employment_kind:
        raise Error('Tax-base resolver employment kind mismatch')
    chain = await _scope_chain(db, company_id, scope.id)
    rows = await _rules_in_chain(db, company_id, chain, effective_date)
    return [row for key, row in rows.items() if key[0] == _component(component)
            and key[1] in (None, employment_kind) and key[2] in (None, tax_profile_category)]


async def scoped_tax_policy_boundaries(db, *, company_id, calculation_id, contract_id, start, end):
    scope = await calculation_tax_policy_scope(db, company_id=company_id, calculation_id=calculation_id)
    if scope is None:
        return []
    calc = await _calculation(db, company_id, calculation_id)
    contract = await _require_calculation_scope(db, company_id, calc, scope)
    if contract.id != contract_id:
        raise Error('Tax-policy boundary calculation ownership mismatch')
    chain = await _scope_chain(db, company_id, scope.id)
    boundaries = set()
    for request in chain:
        profiles = list((await db.scalars(select(PayrollEmployeeTaxProfile).where(
            PayrollEmployeeTaxProfile.company_id == company_id,
            PayrollEmployeeTaxProfile.employment_contract_id == contract_id,
            PayrollEmployeeTaxProfile.correction_scope_id == request.id))).all())
        rules = list((await db.scalars(select(PayrollStatutoryBaseRule).where(
            PayrollStatutoryBaseRule.company_id == company_id,
            PayrollStatutoryBaseRule.correction_scope_id == request.id))).all())
        for row in [*profiles, *(row for row in rules if row.employment_kind in (None, contract.employment_kind))]:
            if row.effective_from > end or (row.effective_to is not None and row.effective_to < start):
                continue
            if start < row.effective_from <= end:
                boundaries.add(row.effective_from)
            if row.effective_to is not None and start <= row.effective_to < end:
                boundaries.add(row.effective_to + timedelta(days=1))
    return sorted(boundaries)


async def materialize_tax_policy_correction_policies(db, *, company_id, request, created_by):
    scope, review, _ = await _reviewed_scope(db, company_id, request.id)
    if created_by != review.reviewed_by:
        raise Error('Only the independent application reviewer can materialize tax policies')
    data = TaxPolicyCorrectionCreate.model_validate(scope.payload)
    if data.calculation_id != scope.calculation_id:
        raise Error('Tax-policy request anchor differs from its payload')
    period = await db.scalar(select(PayrollPeriod).where(
        PayrollPeriod.company_id == company_id, PayrollPeriod.id == scope.payroll_period_id))
    if period is None:
        raise Error('Tax correction payroll month is missing')
    if data.correction_date < period.end_date:
        from app.services.payroll_psp_recalculation_service import allows_final_month_before_end
        contracts = list((await db.scalars(select(EmploymentContract).where(
            EmploymentContract.company_id == company_id, EmploymentContract.employee_id == scope.employee_id,
            EmploymentContract.status != 'cancelled', EmploymentContract.start_date <= period.end_date,
            or_(EmploymentContract.end_date.is_(None), EmploymentContract.end_date >= period.start_date)))).all())
        if not allows_final_month_before_end(data,period,contracts):
            raise Error('Tax correction must follow the reviewed payroll month or verified final settlement')
    snapshot = scope.source_snapshot
    identifiers = snapshot.get('calculation_ids')
    if (not isinstance(identifiers, list) or not identifiers
            or any(type(identifier) is not int or identifier <= 0 for identifier in identifiers)
            or identifiers != sorted(set(identifiers))
            or scope.calculation_id not in identifiers
            or snapshot.get('employee_id') != scope.employee_id
            or snapshot.get('payroll_period_id') != scope.payroll_period_id
            or snapshot.get('parent_scope_id') != scope.parent_scope_id):
        raise Error('Tax correction has invalid source calculation membership')
    members = snapshot.get('calculations')
    if (not isinstance(members, list) or len(members) != len(identifiers)
            or any(not isinstance(member, dict) for member in members)
            or sorted(member.get('id', 0) for member in members) != identifiers):
        raise Error('Tax correction source snapshot membership differs')
    for identifier in identifiers:
        original = await _calculation(db, company_id, identifier)
        await _require_calculation_scope(db, company_id, original, scope)
        old_binding = await db.scalar(select(Binding).where(
            Binding.company_id == company_id, Binding.calculation_id == identifier))
        if (old_binding.scope_id if old_binding else None) != scope.parent_scope_id:
            raise Error('Tax correction parent is not the original employee-month context')
    chain = await _scope_chain(db, company_id, scope.parent_scope_id) if scope.parent_scope_id else []
    if chain and (chain[0].employee_id != scope.employee_id or chain[0].payroll_period_id != scope.payroll_period_id):
        raise Error('Tax-policy parent belongs to another employee month')
    prepared = {'profile_ids': [], 'rule_ids': []}
    for model, changes, key in (
        (PayrollEmployeeTaxProfile, data.changes.profiles, 'profile_ids'),
        (PayrollStatutoryBaseRule, data.changes.rules, 'rule_ids'),
    ):
        existing = list((await db.scalars(select(model).where(
            model.company_id == company_id, model.correction_scope_id == scope.id))).all())
        used = set()
        intervals = {}
        for item in changes:
            if item.effective_from < period.start_date or item.effective_to > period.end_date:
                raise Error('Tax-policy correction window must remain inside its employee month')
            values = item.model_dump()
            if model is PayrollEmployeeTaxProfile:
                contract = await db.scalar(select(EmploymentContract).where(
                    EmploymentContract.company_id == company_id,
                    EmploymentContract.id == item.employment_contract_id,
                    EmploymentContract.employee_id == scope.employee_id))
                if contract is None:
                    raise Error('Corrected tax profile belongs to another employee')
                if item.effective_from < contract.start_date or (contract.end_date and item.effective_to > contract.end_date):
                    raise Error('Corrected tax profile falls outside employment')
                if item.category == 'standard':
                    if item.tax_evidence_id is not None:
                        raise Error('Standard tax profile must not reference special evidence')
                else:
                    if item.tax_evidence_id is None:
                        raise Error('Corrected special profile requires verified evidence')
                    await require_evidence_window(db, company_id=company_id, employee_id=scope.employee_id,
                        evidence_id=item.tax_evidence_id,
                        entitlement_type='benefit' if item.category == 'benefit_eligible' else 'exemption',
                        entitlement_code=item.benefit_code if item.category == 'benefit_eligible' else item.exemption_code,
                        effective_from=item.effective_from, effective_to=item.effective_to)
                selector = item.employment_contract_id
            else:
                selector = (item.component, item.employment_kind, item.tax_profile_category)
            for previous_start, previous_end in intervals.setdefault(selector, []):
                if item.effective_from <= previous_end and previous_start <= item.effective_to:
                    raise Error('Tax-policy changes overlap the same selector')
            intervals[selector].append((item.effective_from, item.effective_to))
            day = item.effective_from
            while day <= item.effective_to:
                if model is PayrollEmployeeTaxProfile:
                    previous = await _profile_in_chain(db, company_id, chain, item.employment_contract_id, day, ordinary=True)
                else:
                    previous = (await _rules_in_chain(db, company_id, chain, day, ordinary=True)).get(selector)
                if (previous.id if previous else None) != item.supersedes_id:
                    raise Error('Tax-policy correction must supersede the effective exact selector')
                day += timedelta(days=1)
            matching = [row for row in existing if all(getattr(row, field) == value for field, value in values.items())]
            if matching:
                if len(matching) != 1 or matching[0].id in used or matching[0].created_by != created_by:
                    raise Error('Ambiguous persisted correction policy')
                row = matching[0]
            else:
                if existing:
                    raise Error('Persisted correction policies differ from the approved request')
                kwargs = dict(company_id=company_id, correction_scope_id=scope.id, created_by=created_by, **values)
                if model is PayrollEmployeeTaxProfile:
                    kwargs['employee_id'] = scope.employee_id
                row = model(**kwargs)
                db.add(row)
                await db.flush()
            used.add(row.id)
            prepared[key].append(row.id)
        if existing and used != {row.id for row in existing}:
            raise Error('Persisted correction policy membership differs from the request')
    return prepared

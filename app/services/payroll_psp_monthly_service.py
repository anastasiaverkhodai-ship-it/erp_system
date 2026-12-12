"""Server-derived employee/month PSP decisions over native immutable earnings.

No caller can select an entitlement amount, a legacy mode or a favourable
claim revision. SQL independently verifies the same native source witnesses.
"""
from calendar import monthrange
from dataclasses import asdict
from decimal import Decimal as D
from sqlalchemy import select, or_
from app.models.employment_contract import EmploymentContract
from app.models.payroll import PayrollCalculation as Calculation, PayrollCalculationLine as Earning, PayrollPeriod
from app.models.payroll_psp import PayrollPSPMonthlyDecision as Decision, PayrollCalculationPSPBinding as Binding
from app.models.payroll_statutory import PayrollStatutoryResult as Result, PayrollStatutoryResultLine as TaxLine
from app.services.payroll_revision_service import current_calculation_filter
from app.services.payroll_tax_policy_correction_source import canonical, snapshot_row, source_hash
from app.services.payroll_psp_claim_context import load_approved_psp_claim_context
from app.services.payroll_psp_resolver import PSPBlocked, VerifiedIncome, IncomeKind, resolve_psp_entitlement
from app.services.payroll_psp_catalog_binding import NORMATIVE_VERSION, NORMATIVE_MANIFEST_SHA256


async def calculation_psp_decision(db, *, company_id, calculation_id):
    binding = await db.scalar(select(Binding).where(Binding.company_id == company_id,
        Binding.calculation_id == calculation_id))
    if binding is None:
        return None, None
    decision = await db.scalar(select(Decision).where(Decision.company_id == company_id,
        Decision.id == binding.decision_id))
    if (decision is None or decision.source_scope_sha256 != source_hash(decision.source_snapshot)
            or decision.decision_sha256 != source_hash(decision.decision)
            or calculation_id not in decision.source_snapshot.get('calculation_ids', [])):
        raise PSPBlocked('INVALID_FROZEN_MONTHLY_DECISION')
    return binding, decision


async def monthly_source(db, *, company_id, calculation):
    from app.services.payroll_tax_policy_correction_context import calculation_tax_policy_scope
    period = await db.get(PayrollPeriod, calculation.payroll_period_id, populate_existing=True)
    contract = await db.get(EmploymentContract, calculation.employment_contract_id, populate_existing=True)
    if period is None or contract is None or period.company_id != company_id or contract.company_id != company_id:
        raise PSPBlocked('MONTH_SOURCE_OWNERSHIP_MISMATCH')
    month = period.start_date.replace(day=1)
    if period.start_date != month or period.end_date.day != monthrange(month.year, month.month)[1]:
        raise PSPBlocked('COMPLETE_CALENDAR_MONTH_REQUIRED')
    contracts = list((await db.scalars(select(EmploymentContract).where(
        EmploymentContract.company_id == company_id, EmploymentContract.employee_id == contract.employee_id,
        EmploymentContract.status != 'cancelled', EmploymentContract.start_date <= period.end_date,
        or_(EmploymentContract.end_date.is_(None), EmploymentContract.end_date >= period.start_date))
        .order_by(EmploymentContract.id))).all())
    # A complete set of peers cannot authorize an excluded target contract.
    if contract.id not in {row.id for row in contracts}:
        raise PSPBlocked('CONTRACT_OUTSIDE_MONTH', 'Employment contract does not cover payroll period')
    if any(row.employment_kind not in {'primary', 'internal_secondary', 'external_secondary'} for row in contracts):
        raise PSPBlocked('UNCLASSIFIED_EMPLOYEE_CONTRACTS')
    calculations = list((await db.scalars(select(Calculation).where(Calculation.company_id == company_id,
        Calculation.payroll_period_id == period.id,
        Calculation.employment_contract_id.in_([row.id for row in contracts]), current_calculation_filter())
        .order_by(Calculation.id))).all())
    if (len(calculations) != len(contracts) or calculation.id not in {row.id for row in calculations}
            or {row.employment_contract_id for row in calculations} != {row.id for row in contracts}):
        raise PSPBlocked('COMPLETE_EMPLOYEE_MONTH_REQUIRED')
    context = await load_approved_psp_claim_context(db, company_id=company_id,
        employee_id=contract.employee_id, income_month=month)
    source = dict(schema='payroll-psp-month-source-v1', company_id=company_id,
        employee_id=contract.employee_id, payroll_period_id=period.id, income_month=month,
        calculation_ids=[row.id for row in calculations], period=snapshot_row(period),
        contracts=[snapshot_row(row) for row in contracts], calculations=[], incomes=[],
        claim=context.proof, claim_selection={'mode': 'latest_as_of_month'}, legacy=None)
    kinds = {'salary': IncomeKind.SALARY, 'supplement': IncomeKind.SALARY,
        'minimum_wage': IncomeKind.SALARY, 'leave_compensation': IncomeKind.SALARY,
        'vacation_pay': IncomeKind.LEAVE, 'sick_pay': IncomeKind.SICK, 'severance': IncomeKind.SEVERANCE}
    incomes, scopes = [], set()
    for calc in calculations:
        lines = list((await db.scalars(select(Earning).where(Earning.company_id == company_id,
            Earning.payroll_calculation_id == calc.id).order_by(Earning.line_no))).all())
        if sum((line.amount for line in lines), D(0)) != calc.gross_amount:
            raise PSPBlocked('EARNING_SOURCES_DO_NOT_RECONCILE')
        scope = await calculation_tax_policy_scope(db, company_id=company_id, calculation_id=calc.id)
        scopes.add(scope.id if scope else None)
        source['calculations'].append(dict(snapshot_row(calc), earning_lines=[snapshot_row(line) for line in lines],
            tax_policy_scope_id=scope.id if scope else None))
        for line in lines:
            kind = kinds.get(line.line_type)
            classification_proof = None
            if line.line_type == 'manual_adjustment':
                from app.services.payroll_income_classification_service import approved_income_classification
                _, classification_proof = await approved_income_classification(db, company_id=company_id, line=line)
                kind = IncomeKind.SALARY
            if kind is None:
                # Date approval alone does not establish a wage classification.
                raise PSPBlocked('NATIVE_WAGE_CLASSIFICATION_REQUIRED', str(line.id))
            incomes.append(VerifiedIncome(str(line.id), company_id, contract.employee_id, month, line.amount, kind, reviewed_adjustment=classification_proof is not None))
            income_source = dict(payroll_calculation_line_id=line.id, calculation_id=calc.id,
                source_effective_from=line.source_effective_from, source_effective_to=line.source_effective_to,
                income_month=month, amount=line.amount, classification=kind.value,
                source_proof=dict(schema='payroll-psp-income-source-v1', earning_line=snapshot_row(line),
                    calculation_id=calc.id, correction_basis_sha256=source_hash(calc.minimum_wage_assessment)))
            if classification_proof is not None:
                income_source['source_proof'].update(schema='payroll-psp-income-source-v2', classification_proof=classification_proof)
            source['incomes'].append(income_source)
    if len(scopes) != 1:
        raise PSPBlocked('INCONSISTENT_EMPLOYEE_MONTH_TAX_SCOPE')
    scope_id = next(iter(scopes))
    from app.services.payroll_minimum_wage_correction_service import reviewed_minimum_wage_claim_selection
    minimum_selection = await reviewed_minimum_wage_claim_selection(db, company_id=company_id,
        calculations=calculations, claim_context=context.proof)
    from app.services.payroll_employment_expansion_service import reviewed_employment_claim_selection
    employment_selection = await reviewed_employment_claim_selection(db, company_id=company_id,
        calculations=calculations, claim_context=context.proof)
    if employment_selection is not None:
        source['claim_selection'] = employment_selection
    elif minimum_selection is not None:
        source['claim_selection'] = minimum_selection
    elif scope_id is not None:
        from app.models.payroll_tax_policy_correction import PayrollTaxPolicyCorrectionRequest
        request = await db.get(PayrollTaxPolicyCorrectionRequest, scope_id)
        if request.source_snapshot.get('schema') == 'payroll-tax-policy-source-v2':
            if request.source_snapshot.get('psp_claim_context') != canonical(context.proof):
                raise PSPBlocked('PSP_CLAIM_CHANGED_SINCE_TAX_REVIEW')
            source['claim_selection'] = {'mode': 'reviewed_tax_policy', 'tax_policy_request_id': scope_id}
    entitlement = canonical(asdict(resolve_psp_entitlement(income_month=month, company_id=company_id,
        employee_id=contract.employee_id, claim=context.verified_claim, incomes=tuple(incomes))))
    return calculations, canonical(source), entitlement


def decision_allocations(calculations, plans):
    """Preserve the engine's primary-contract-first deduction order."""
    rows = []
    for groups in plans.values():
        for group in groups:
            if group['component'].value != 'personal_income_tax':
                continue
            profile = group.get('benefit_profile', group['profile'])
            rule = group.get('benefit_rule', group['rule'])
            sources = {}
            for line, amount, start, end in group['sources']:
                item = sources.setdefault(line.id, dict(payroll_calculation_line_id=line.id,
                    source_amount=D(0), income_effective_from=start, income_effective_to=end))
                item['source_amount'] += amount
                item['income_effective_from'] = min(start, item['income_effective_from'])
                item['income_effective_to'] = max(end, item['income_effective_to'])
                if line.line_type == 'manual_adjustment':
                    item.setdefault('reviewed_income_parts', []).append(dict(
                        source_amount=amount, income_effective_from=start, income_effective_to=end))
            rows.append(dict(calculation_id=group['calc'].id, component='personal_income_tax',
                source_rate_id=group['rate'].id, source_tax_profile_id=profile.id if profile else None,
                source_base_rule_id=rule.id if rule else None, source_line_ids=sorted(sources),
                gross_base_amount=group['amount'], taxable_base_before_psp=group['base'] + group['benefit'],
                benefit_amount_applied=group['benefit'], taxable_base_after_psp=group['base'],
                sources=list(sources.values())))
    # A fully cancelled earning can leave an actual zero calculation without
    # income lines. Keep its monthly binding; do not invent a taxable source.
    expected = {row.id for row in calculations if row.gross_amount or plans.get(row.id)}
    if {row['calculation_id'] for row in rows} != expected:
        raise PSPBlocked('COMPLETE_PIT_ALLOCATION_REQUIRED')
    return canonical(rows)


async def prepare_monthly_plan(db, *, company_id, calculation, actor_user_id):
    from app.services.payroll_dated_employee_statutory import dated_employee_plan
    calculations, source, entitlement = await monthly_source(db, company_id=company_id, calculation=calculation)
    bindings = []
    for calc in calculations:
        binding, stored = await calculation_psp_decision(db, company_id=company_id, calculation_id=calc.id)
        if binding:
            bindings.append((binding, stored))
    if bindings:
        if len(bindings) != len(calculations) or len({binding.decision_id for binding, _ in bindings}) != 1:
            raise PSPBlocked('COORDINATED_EMPLOYEE_MONTH_REPLACEMENT_REQUIRED')
        decision = bindings[0][1]
        # A reviewed update never rewrites an existing decision. A new complete
        # payroll revision is required even if its rounded tax happens to agree.
        if decision.source_snapshot.get('legacy'):
            source['legacy'] = decision.source_snapshot['legacy']
            entitlement = decision.decision['entitlement']
        if source != decision.source_snapshot:
            raise PSPBlocked('MONTH_SOURCE_CHANGED_REQUIRES_NEW_REVISION')
    else:
        if await db.scalar(select(Result.id).where(Result.company_id == company_id,
                Result.payroll_calculation_id.in_([calc.id for calc in calculations])).limit(1)):
            raise PSPBlocked('EXISTING_PEER_REQUIRES_COORDINATED_REPLACEMENT')
        decision = None
        if source['claim']['entitlement_claim_id'] is None:
            # Generic amount overrides are never sufficient evidence for a new
            # entitlement. Only a migration-witnessed frozen lineage may replay.
            _, legacy_plans = await dated_employee_plan(db, company_id=company_id, calculation=calculation)
            if any(group['benefit'] for groups in legacy_plans.values() for group in groups):
                from app.services.payroll_psp_legacy_service import prove_legacy_psp
                source['legacy'], entitlement = await prove_legacy_psp(db, company_id=company_id,
                    calculations=calculations, plans=legacy_plans, entitlement=entitlement)
    planned, plans = await dated_employee_plan(db, company_id=company_id, calculation=calculation,
        psp_entitlement=entitlement)
    if {row.id for row in planned} != set(source['calculation_ids']):
        raise PSPBlocked('MONTH_MEMBERSHIP_CHANGED')
    allocations = decision_allocations(planned, plans)
    if sum((D(row['benefit_amount_applied']) for row in allocations), D(0)) != D(entitlement['applied']):
        raise PSPBlocked('ENTITLEMENT_EXCEEDS_ELIGIBLE_TAXABLE_WAGE')
    mode = ('LEGACY_FROZEN_REPLAY' if source['legacy'] else 'NO_CLAIM'
        if source['claim']['entitlement_claim_id'] is None else 'AUTHORITATIVE_CLAIM'
        if D(entitlement['applied']) else 'INELIGIBLE')
    body = dict(schema='payroll-psp-decision-v1', mode=mode, entitlement=entitlement,
        allocations=allocations, normative_manifest_sha256=NORMATIVE_MANIFEST_SHA256)
    if decision:
        if body != decision.decision:
            raise PSPBlocked('FROZEN_MONTHLY_ALLOCATION_MISMATCH')
    else:
        decision = Decision(company_id=company_id, employee_id=source['employee_id'],
            payroll_period_id=calculation.payroll_period_id,
            income_month=__import__('datetime').date.fromisoformat(source['income_month']),
            source_scope_sha256=source_hash(source), source_snapshot=source, decision=body,
            decision_sha256=source_hash(body), normative_version=NORMATIVE_VERSION,
            normative_manifest_sha256=NORMATIVE_MANIFEST_SHA256, created_by=actor_user_id)
        db.add(decision)
        await db.flush()
        for calc in calculations:
            db.add(Binding(company_id=company_id, calculation_id=calc.id, decision_id=decision.id))
        await db.flush()
    return planned, plans, decision

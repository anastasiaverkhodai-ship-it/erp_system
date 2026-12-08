"""Read-only source proof for a complete historical employee-month correction.

Old monthly statutory rows are reconstructed from frozen earnings and their
resolved native policies without adding source links to historical results.
The request hash is server-derived and never supplied as authorization by a client.
"""
from collections import defaultdict
from dataclasses import asdict
from datetime import date, datetime
from decimal import Decimal as D
from enum import Enum
import hashlib
import json
from types import SimpleNamespace
from sqlalchemy import select, or_
from app.models.employment_contract import EmploymentContract
from app.models.payroll import PayrollCalculation, PayrollCalculationLine, PayrollPeriod
from app.models.payroll_statutory import PayrollStatutoryResult as Result, PayrollStatutoryResultLine as Line, PayrollStatutoryLineSource as Source, PayrollStatutoryRate
from app.models.payroll_tax import PayrollEmployeeTaxProfile, PayrollStatutoryBaseRule
from app.models.payroll_employee_tax_evidence import PayrollEmployeeTaxEvidence
from app.services.payroll_revision_service import current_calculation_filter


class TaxPolicyCorrectionError(ValueError):
    pass


def canonical(value):
    if isinstance(value, Enum):
        return canonical(value.value)
    if value is None or isinstance(value, (str, int, bool)):
        return value
    if isinstance(value, D):
        if not value.is_finite():
            raise TaxPolicyCorrectionError('Nonfinite tax correction source')
        # ORM values may be reloaded with the database scale (40000.00)
        # after an equivalent in-memory Decimal(40000). Hash semantic money,
        # without context-dependent Decimal.normalize() rounding.
        fixed = format(value, 'f')
        return '0' if value == 0 else fixed.rstrip('0').rstrip('.') if '.' in fixed else fixed
    if isinstance(value, (date, datetime)):
        return value.isoformat()
    if isinstance(value, (list, tuple)):
        return [canonical(item) for item in value]
    if isinstance(value, dict):
        return {str(key): canonical(item) for key, item in sorted(value.items())}
    raise TaxPolicyCorrectionError('Unsupported tax correction source type')


def snapshot_row(row):
    return canonical({column.name: getattr(row, column.name) for column in row.__table__.columns})


def source_hash(value):
    return hashlib.sha256(json.dumps(canonical(value), sort_keys=True,
        separators=(',', ':'), ensure_ascii=False).encode()).hexdigest()


def plan_proof(groups):
    proof = []
    for group in groups:
        profile = group.get('benefit_profile', group['profile'])
        rule = group.get('benefit_rule', group['rule'])
        sources={}
        for line,amount,start,end in group['sources']:
            item=sources.setdefault(line.id,dict(payroll_calculation_line_id=line.id,
                source_amount=D(0),income_effective_from=start,income_effective_to=end))
            item['source_amount']+=amount
            item['income_effective_from']=min(item['income_effective_from'],start)
            item['income_effective_to']=max(item['income_effective_to'],end)
        proof.append(dict(component=group['component'].value, source_rate_id=group['rate'].id,
            source_tax_profile_id=profile.id if profile else None,
            source_base_rule_id=rule.id if rule else None, rate=group['rate'].rate,
            base_rule_code=rule.rule_code if rule else None,
            base_rule_version=rule.rule_version if rule else None,
            base_amount=group['base'].quantize(D('.01')), amount=group['tax'],
            gross_base_amount=group['amount'], benefit_amount_applied=group['benefit'],
            minimum_base_amount_applied=group['floor'], maximum_base_amount_applied=group['ceiling'],
            exemption_applied=group['exempt'],
            sources=list(sources.values())))
    return canonical(proof)


def verify_statutory_reconstruction(lines, proof):
    """Compare exact policies and money, allowing merged identical policy rows."""
    def totals(rows):
        result = defaultdict(lambda: [D(0), D(0), D(0), D(0)])
        for row in rows:
            key = tuple(row[name] for name in ('component', 'source_rate_id',
                'source_tax_profile_id', 'source_base_rule_id', 'exemption_applied',
                'base_rule_code', 'base_rule_version')) + (D(row['rate']),) + tuple(
                    None if row[name] is None else D(row[name])
                    for name in ('minimum_base_amount_applied','maximum_base_amount_applied'))
            for index, name in enumerate(('base_amount', 'amount', 'gross_base_amount', 'benefit_amount_applied')):
                value = row[name]
                if value is None:
                    raise TaxPolicyCorrectionError('Historical statutory base metadata requires documentary reconstruction')
                result[key][index] += D(value)
        return dict(result)
    if totals([snapshot_row(row) for row in lines]) != totals(proof):
        raise TaxPolicyCorrectionError('Frozen historical tax reconstruction differs from saved statutory result')


def verify_dated_source_membership(lines, sources, proof):
    fields=('component','source_rate_id','source_tax_profile_id','source_base_rule_id','exemption_applied')
    def policy(row):
        return tuple(row[name] for name in fields)+(D(row['rate']),)
    actual=defaultdict(lambda:D(0));expected=defaultdict(lambda:D(0))
    by_id={row.id:snapshot_row(row) for row in lines}
    for source in sources:
        row=by_id.get(source['statutory_line_id'])
        if row is None:
            raise TaxPolicyCorrectionError('Historical statutory source has no matching line')
        key=policy(row)+(source['payroll_calculation_line_id'],
            source['income_effective_from'],source['income_effective_to'])
        actual[key]+=D(source['source_amount'])
    for row in proof:
        for source in row['sources']:
            key=policy(row)+(source['payroll_calculation_line_id'],
                source['income_effective_from'],source['income_effective_to'])
            expected[key]+=D(source['source_amount'])
    if dict(actual)!=dict(expected):
        raise TaxPolicyCorrectionError('Sealed historical sources differ from verified earning attribution')


async def legacy_monthly_policy_proof(db, *, company_id, calculation, period):
    """Replay the original monthly writer's policy metadata without writes.

    A monthly PSP policy can be referenced by a peer that consumes zero benefit.
    Dated rows instead reference that peer's own policy. Both representations
    must be authenticated, not made equal by discarding their source IDs.
    """
    from app.models.payroll_statutory import PayrollStatutoryComponent as Component
    from app.services.payroll_statutory_service import (
        resolve_statutory_rate,resolve_payroll_employee_tax_profile,
        resolve_payroll_statutory_base_rule,round_money,
    )
    from app.services.payroll_employee_tax_base_service import employee_component_base
    contract=await db.get(EmploymentContract,calculation.employment_contract_id)
    day=min(period.end_date,contract.end_date or period.end_date)
    profile=await resolve_payroll_employee_tax_profile(db,company_id=company_id,
        employee_id=contract.employee_id,employment_contract_id=contract.id,effective_date=day)
    proof=[]
    for component in Component:
        rate=await resolve_statutory_rate(db,company_id=company_id,component=component,
            employee_id=contract.employee_id,effective_date=day)
        rule=await resolve_payroll_statutory_base_rule(db,company_id=company_id,component=component,
            employment_kind=contract.employment_kind,tax_profile_category=profile.category if profile else None,
            effective_date=day)
        values,tax,metadata=await employee_component_base(db,company_id=company_id,period=period,
            calculation=calculation,contract=contract,component=component,rate=rate.rate,profile=profile,rule=rule)
        base,benefit,floor,ceiling,exempt=values
        row=dict(component=component.value,source_rate_id=rate.id,
            source_tax_profile_id=profile.id if profile else None,
            source_base_rule_id=rule.id if rule else None,rate=rate.rate,
            base_rule_code=rule.rule_code if rule else None,base_rule_version=rule.rule_version if rule else None,
            base_amount=base,amount=tax if tax is not None else round_money(base*rate.rate),
            gross_base_amount=calculation.gross_amount,benefit_amount_applied=benefit,
            minimum_base_amount_applied=floor,maximum_base_amount_applied=ceiling,
            exemption_applied=exempt)
        row.update(metadata)
        proof.append(row)
    return canonical(proof)


def verify_component_attribution(monthly,dated):
    def amounts(rows):
        totals=defaultdict(lambda:[D(0),D(0),D(0),D(0)])
        for row in rows:
            for index,name in enumerate(('gross_base_amount','base_amount','benefit_amount_applied','amount')):
                totals[row['component']][index]+=D(row[name])
        return dict(totals)
    if amounts(monthly)!=amounts(dated):
        raise TaxPolicyCorrectionError('Dated source attribution differs from verified original monthly amounts')


async def capture_tax_policy_correction_source(db, *, company_id, data):
    from app.services.payroll_tax_policy_correction_context import calculation_tax_policy_scope
    from app.services.payroll_dated_employee_statutory import dated_employee_plan
    from app.services.payroll_correction_basis import verify_basis
    from app.services.payroll_sick_financial_sources import load_financial_snapshot, sick_settlement_chain
    from app.services.payroll_sick_settlement_service import sick_settlement_summary
    from app.services.payroll_accounting_service import get_payroll_accounting_journal
    original = await db.scalar(select(PayrollCalculation).where(
        PayrollCalculation.company_id==company_id, PayrollCalculation.id==data.calculation_id,
        current_calculation_filter()).execution_options(populate_existing=True))
    if original is None:
        raise TaxPolicyCorrectionError('Current payroll calculation not found in company')
    contract = await db.get(EmploymentContract, original.employment_contract_id)
    period = await db.get(PayrollPeriod, original.payroll_period_id)
    if contract is None or period is None or contract.company_id!=company_id or period.company_id!=company_id:
        raise TaxPolicyCorrectionError('Tax correction employee or month ownership mismatch')
    if data.evidence_date > data.correction_date:
        raise TaxPolicyCorrectionError('Correction date must follow documentary evidence')
    contracts = list((await db.scalars(select(EmploymentContract).where(
        EmploymentContract.company_id==company_id, EmploymentContract.employee_id==contract.employee_id,
        EmploymentContract.status!='cancelled', EmploymentContract.start_date<=period.end_date,
        or_(EmploymentContract.end_date.is_(None), EmploymentContract.end_date>=period.start_date))
        .order_by(EmploymentContract.id).execution_options(populate_existing=True))).all())
    from app.services.payroll_psp_recalculation_service import allows_final_month_before_end
    if data.correction_date < period.end_date and not allows_final_month_before_end(data,period,contracts):
        raise TaxPolicyCorrectionError('Correction date must follow payroll month or verified final settlement')
    calculations = list((await db.scalars(select(PayrollCalculation).where(
        PayrollCalculation.company_id==company_id, PayrollCalculation.payroll_period_id==period.id,
        PayrollCalculation.employment_contract_id.in_([row.id for row in contracts]), current_calculation_filter())
        .order_by(PayrollCalculation.id).execution_options(populate_existing=True))).all())
    if (len(calculations)!=len(contracts) or
            {row.employment_contract_id for row in calculations}!={row.id for row in contracts}):
        raise TaxPolicyCorrectionError('Complete employee month is required for tax policy correction')
    parents = set()
    for calc in calculations:
        scope = await calculation_tax_policy_scope(db, company_id=company_id, calculation_id=calc.id)
        parents.add(scope.id if scope else None)
    if len(parents)!=1:
        raise TaxPolicyCorrectionError('Employee month has inconsistent approved tax policy scopes')
    parent = parents.pop()
    snapshot = dict(schema='payroll-tax-policy-source-v2',company_id=company_id,
        employee_id=contract.employee_id,payroll_period_id=period.id,parent_scope_id=parent,
        calculation_ids=[row.id for row in calculations],period=snapshot_row(period),
        contracts=[snapshot_row(row) for row in contracts],calculations=[])
    from app.services.payroll_psp_claim_context import load_approved_psp_claim_context
    from app.services.payroll_psp_monthly_service import calculation_psp_decision
    psp_context=await load_approved_psp_claim_context(db,company_id=company_id,
        employee_id=contract.employee_id,income_month=period.start_date.replace(day=1))
    snapshot['psp_claim_context']=canonical(psp_context.proof)
    psp_entitlement=None
    psp_ids=set()
    # Validate all immutable earning bases before deriving any replacement.
    for calc in calculations:
        lines=list((await db.scalars(select(PayrollCalculationLine).where(
            PayrollCalculationLine.company_id==company_id,PayrollCalculationLine.payroll_calculation_id==calc.id)
            .order_by(PayrollCalculationLine.line_no))).all())
        working=calc
        earning_lines=[line for line in lines if line.line_type!='severance']
        if len(earning_lines)!=len(lines):
            working=SimpleNamespace(**{name:getattr(calc,name) for name in
                ('company_id','payroll_period_id','payroll_input_id','employment_contract_id','currency_code','minimum_wage_assessment')},
                gross_amount=sum((line.amount for line in earning_lines),D(0)))
        verify_basis(working,earning_lines)
        result=await db.scalar(select(Result).where(Result.company_id==company_id,
            Result.payroll_calculation_id==calc.id))
        if result is None:
            raise TaxPolicyCorrectionError('Save all original statutory results before requesting a correction')
        statutory=list((await db.scalars(select(Line).where(Line.company_id==company_id,
            Line.payroll_statutory_result_id==result.id).order_by(Line.id))).all())
        sources=list((await db.scalars(select(Source).where(Source.company_id==company_id,
            Source.statutory_line_id.in_([line.id for line in statutory])).order_by(Source.id))).all())
        financial=await load_financial_snapshot(db,company_id=company_id,calculation_id=calc.id)
        journal=await get_payroll_accounting_journal(db,company_id=company_id,payroll_calculation_id=calc.id)
        if journal is not None and (journal.status!='posted' or journal.entry_date>data.correction_date):
            raise TaxPolicyCorrectionError('Original accrual must be posted no later than correction date')
        recognition=[]
        if journal is not None:
            from app.services.payroll_sick_financial_sources import recognized_sick_chain
            recognition=await recognized_sick_chain(db,company_id=company_id,
                calculation_id=calc.id,as_of=data.correction_date,error_type=TaxPolicyCorrectionError)
        psp_binding,psp_decision=await calculation_psp_decision(db,company_id=company_id,calculation_id=calc.id)
        psp_ids.add(psp_decision.id if psp_decision else None)
        if psp_decision is not None:
            psp_entitlement=psp_decision.decision['entitlement']
        elif not result.psp_legacy_accepted:
            raise TaxPolicyCorrectionError('Original PIT result lacks its native PSP decision')
        item=snapshot_row(calc)
        item.update(psp_binding=snapshot_row(psp_binding) if psp_binding else None,
            psp_decision=snapshot_row(psp_decision) if psp_decision else None)
        item.update(recognition_journals=[snapshot_row(row) for row in recognition],lines=[snapshot_row(line) for line in lines],statutory=dict(header=snapshot_row(result),
            lines=[snapshot_row(line) for line in statutory],sources=[snapshot_row(row) for row in sources]),
            financial=canonical(asdict(financial)),journal=snapshot_row(journal) if journal else None,
            accounting_mode='signed_delta' if journal else 'full_new_accrual',
            settlement=canonical(await sick_settlement_summary(db,company_id=company_id,
                calculation_id=calc.id,as_of=data.correction_date)),
            settlement_chain=list(await sick_settlement_chain(db,company_id=company_id,calculation_id=calc.id)))
        snapshot['calculations'].append(item)
    # Read-only reconstruction authenticates old ordinary results even when
    # their original writer predates the dated statutory source-link table.
    if len(psp_ids)!=1:
        raise TaxPolicyCorrectionError('Historical employee month has mixed PSP decision contexts')
    planned_calculations, plans=await dated_employee_plan(db,company_id=company_id,calculation=original,
        psp_entitlement=psp_entitlement)
    if {calc.id for calc in planned_calculations}!=set(snapshot['calculation_ids']):
        raise TaxPolicyCorrectionError('Historical source reconstruction has different employee scope')
    for calc,item in zip(calculations,snapshot['calculations']):
        proof=plan_proof(plans[calc.id])
        old_lines=list((await db.scalars(select(Line).where(Line.company_id==company_id,
            Line.payroll_statutory_result_id==item['statutory']['header']['id']).order_by(Line.id))).all())
        from app.models.payroll_statutory import PayrollDatedStatutorySeal
        seal=await db.scalar(select(PayrollDatedStatutorySeal.payroll_statutory_result_id).where(
            PayrollDatedStatutorySeal.company_id==company_id,
            PayrollDatedStatutorySeal.payroll_statutory_result_id==item['statutory']['header']['id']))
        if seal is None and not item['statutory']['sources']:
            if parent is not None:
                raise TaxPolicyCorrectionError('Reviewed tax scope requires sealed dated statutory sources')
            monthly=await legacy_monthly_policy_proof(db,company_id=company_id,calculation=calc,period=period)
            verify_statutory_reconstruction(old_lines,monthly)
            verify_component_attribution(monthly,proof)
            item['legacy_policy_proof']=monthly
            item['reconstruction_kind']='VERIFIED_LEGACY_MONTHLY_AND_DATED_ATTRIBUTION'
        else:
            if seal is None:
                raise TaxPolicyCorrectionError('Dated historical statutory sources are not sealed')
            verify_statutory_reconstruction(old_lines,proof)
            verify_dated_source_membership(old_lines,item['statutory']['sources'],proof)
            item['reconstruction_kind']='VERIFIED_SEALED_DATED'
        item['reconstructed_plan']=proof
    native={}
    from app.models.payroll_tax_policy_correction import PayrollTaxPolicyCorrectionRequest
    parent_ids=[];ancestor=parent
    while ancestor is not None:
        if ancestor in parent_ids:
            raise TaxPolicyCorrectionError('Cyclic source tax policy scopes')
        parent_ids.append(ancestor)
        parent_request=await db.get(PayrollTaxPolicyCorrectionRequest,ancestor)
        if parent_request is None or parent_request.company_id!=company_id:
            raise TaxPolicyCorrectionError('Tax policy source parent is missing')
        ancestor=parent_request.parent_scope_id
    selectors=[('profiles',PayrollEmployeeTaxProfile,PayrollEmployeeTaxProfile.employee_id==contract.employee_id),
        ('rules',PayrollStatutoryBaseRule,True),
        ('rates',PayrollStatutoryRate,or_(PayrollStatutoryRate.employee_id.is_(None),PayrollStatutoryRate.employee_id==contract.employee_id))]
    for key,model,selector in selectors:
        scope_filter=[] if model is PayrollStatutoryRate else [or_(
            model.correction_scope_id.is_(None),model.correction_scope_id.in_(parent_ids))]
        rows=list((await db.scalars(select(model).where(model.company_id==company_id,selector,*scope_filter,
            model.effective_from<=period.end_date,or_(model.effective_to.is_(None),model.effective_to>=period.start_date))
            .order_by(model.id).execution_options(populate_existing=True))).all())
        native[key]=[snapshot_row(row) for row in rows]
    evidence=list((await db.scalars(select(PayrollEmployeeTaxEvidence).where(
        PayrollEmployeeTaxEvidence.company_id==company_id,PayrollEmployeeTaxEvidence.employee_id==contract.employee_id)
        .order_by(PayrollEmployeeTaxEvidence.id).execution_options(populate_existing=True))).all())
    native['evidence']=[snapshot_row(row) for row in evidence]
    snapshot['native_policies']=native
    return original,period,calculations,canonical(snapshot)

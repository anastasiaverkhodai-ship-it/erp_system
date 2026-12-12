"""Read exact retained old payroll and documentary inputs of genuinely new peers."""
from calendar import monthrange
from dataclasses import asdict
from sqlalchemy import select,or_
from app.models.employment_contract import EmploymentContract
from app.models.payroll import PayrollCalculation,PayrollPeriod
from app.models.payroll_disbursement import PayrollDisbursement
from app.models.journal_entry import JournalEntry
from app.models.payroll_tax_remittance import PayrollTaxRemittance,PayrollTaxRemittanceLine
from app.models.payroll_tax import PayrollEmployeeTaxProfile,PayrollStatutoryBaseRule
from app.models.payroll_statutory import PayrollStatutoryRate
from app.models.payroll_employee_tax_evidence import PayrollEmployeeTaxEvidence
from app.services.payroll_revision_service import current_calculation_filter
from app.services.payroll_employment_expansion_fresh import capture_fresh_salary_input,EmploymentExpansionError as Error
from app.services.payroll_psp_retained_replay import replay_retained_employee_decision
from app.services.payroll_psp_claim_context import load_approved_psp_claim_context
from app.services.payroll_tax_policy_correction_context import calculation_tax_policy_scope,_scope_chain
from app.services.payroll_tax_policy_correction_source import canonical,source_hash,snapshot_row
from app.services.payroll_sick_financial_sources import load_financial_snapshot,recognized_sick_chain,sick_settlement_chain


async def capture_employment_expansion(db,*,company_id,data):
    originals,period,old_decision,replayed=await replay_retained_employee_decision(db,
        company_id=company_id,calculation_id=data.calculation_id)
    if (period.status!='finalized' or period.start_date.day!=1
            or period.end_date.day!=monthrange(period.start_date.year,period.start_date.month)[1]
            or data.correction_date<period.end_date):
        raise Error('Employment expansion requires a finalized complete month and actual later accounting date')
    employee_id=old_decision.employee_id
    contracts=list((await db.scalars(select(EmploymentContract).where(EmploymentContract.company_id==company_id,
        EmploymentContract.employee_id==employee_id,EmploymentContract.status!='cancelled',
        EmploymentContract.start_date<=period.end_date,
        or_(EmploymentContract.end_date.is_(None),EmploymentContract.end_date>=period.start_date))
        .order_by(EmploymentContract.id).execution_options(populate_existing=True))).all())
    current=list((await db.scalars(select(PayrollCalculation).where(PayrollCalculation.company_id==company_id,
        PayrollCalculation.payroll_period_id==period.id,
        PayrollCalculation.employment_contract_id.in_([row.id for row in contracts]),current_calculation_filter())
        .order_by(PayrollCalculation.id).execution_options(populate_existing=True))).all())
    old_ids=[row.id for row in originals]
    if [row.id for row in current]!=old_ids:
        raise Error('Every existing peer must belong to the exact complete retained decision')
    old_contract_ids={row.employment_contract_id for row in originals}
    old_contracts=[row for row in contracts if row.id in old_contract_ids]
    fresh=[row for row in contracts if row.id not in old_contract_ids]
    if (not fresh or len(old_contracts)!=len(originals)
            or any(row.end_date is None or row.status!='ended' for row in old_contracts)
            or any(row.start_date<=max(old.end_date for old in old_contracts) for row in fresh)):
        raise Error('New employment must start after every retained employer contract ended')
    if {row.id for row in fresh}!={row.employment_contract_id for row in data.fresh_contract_norms}:
        raise Error('Norm evidence must cover exactly every genuinely fresh contract')
    context=await load_approved_psp_claim_context(db,company_id=company_id,employee_id=employee_id,
        income_month=period.start_date)
    episode=context.proof.get('employment_episode')
    if (episode is None or episode.get('same_month_scope')!='UNCHANGED_ENTITLEMENT_SINGLE_EMPLOYEE_MONTH'
            or episode.get('not_applied_reason') is not None
            or context.verified_claim is None):
        raise Error('Same-month native reemployment and independently reviewed unchanged PSP entitlement required')
    parents=set()
    for calc in originals:
        parent=await calculation_tax_policy_scope(db,company_id=company_id,calculation_id=calc.id)
        parents.add(parent.id if parent else None)
    if len(parents)!=1:raise Error('Retained peers disagree on approved historical tax scope')
    parent_scope_id=parents.pop()
    scopes=await _scope_chain(db,company_id,parent_scope_id) if parent_scope_id is not None else []
    if any(row.payroll_period_id!=period.id or row.employee_id!=employee_id for row in scopes):
        raise Error('Reviewed historical policy scope differs from expanded employee month')
    scope_ids=[row.id for row in scopes]
    native={}
    for key,model,selector in (
            ('profiles',PayrollEmployeeTaxProfile,PayrollEmployeeTaxProfile.employee_id==employee_id),
            ('rules',PayrollStatutoryBaseRule,True),
            ('rates',PayrollStatutoryRate,or_(PayrollStatutoryRate.employee_id.is_(None),PayrollStatutoryRate.employee_id==employee_id))):
        scoped=[] if model is PayrollStatutoryRate else [or_(model.correction_scope_id.is_(None),model.correction_scope_id.in_(scope_ids))]
        rows=list((await db.scalars(select(model).where(model.company_id==company_id,selector,*scoped,
            model.effective_from<=period.end_date,or_(model.effective_to.is_(None),model.effective_to>=period.start_date))
            .order_by(model.id).execution_options(populate_existing=True))).all())
        native[key]=[snapshot_row(row) for row in rows]
    evidence=list((await db.scalars(select(PayrollEmployeeTaxEvidence).where(
        PayrollEmployeeTaxEvidence.company_id==company_id,PayrollEmployeeTaxEvidence.employee_id==employee_id)
        .order_by(PayrollEmployeeTaxEvidence.id).execution_options(populate_existing=True))).all())
    native['evidence']=[snapshot_row(row) for row in evidence]
    by_norm={row.employment_contract_id:row for row in data.fresh_contract_norms}
    fresh_sources=[await capture_fresh_salary_input(db,company_id=company_id,period=period,contract=row,
        norm_evidence=by_norm[row.id],scope_id=parent_scope_id) for row in fresh]
    old_sources=[];chain_ids=set()
    for calc in originals:
        chain=await sick_settlement_chain(db,company_id=company_id,calculation_id=calc.id)
        if chain_ids.intersection(chain):raise Error('Retained financial peer lineages overlap')
        chain_ids.update(chain)
        recognition=await recognized_sick_chain(db,company_id=company_id,calculation_id=calc.id,
            as_of=data.correction_date,error_type=Error)
        old_sources.append(dict(calculation=snapshot_row(calc),financial=asdict(await load_financial_snapshot(db,
            company_id=company_id,calculation_id=calc.id)),recognition_journals=[snapshot_row(row) for row in recognition],
            settlement_chain=list(chain)))
    disbursements=list((await db.scalars(select(PayrollDisbursement).where(PayrollDisbursement.company_id==company_id,
        PayrollDisbursement.payroll_calculation_id.in_(chain_ids)).order_by(PayrollDisbursement.id)
        .execution_options(populate_existing=True))).all())
    if any(row.payment_date>data.correction_date for row in disbursements):
        raise Error('New payroll recognition cannot predate an actual retained settlement')
    remittance_lines=list((await db.scalars(select(PayrollTaxRemittanceLine).where(PayrollTaxRemittanceLine.company_id==company_id,
        PayrollTaxRemittanceLine.payroll_calculation_id.in_(chain_ids)).order_by(PayrollTaxRemittanceLine.id))).all())
    remittances=list((await db.scalars(select(PayrollTaxRemittance).where(PayrollTaxRemittance.company_id==company_id,
        PayrollTaxRemittance.id.in_({row.remittance_id for row in remittance_lines})).order_by(PayrollTaxRemittance.id))).all())
    remittance_journals=list((await db.scalars(select(JournalEntry).where(JournalEntry.company_id==company_id,
        JournalEntry.id.in_({row.journal_entry_id for row in remittances})).order_by(JournalEntry.id))).all())
    if len(remittance_journals)!=len(remittances) or any(row.entry_date>data.correction_date for row in remittance_journals):
        raise Error('Expansion accounting cannot predate an actual retained tax remittance')
    source=canonical(dict(schema='payroll-employment-expansion-source-v1',company_id=company_id,
        employee_id=employee_id,payroll_period_id=period.id,period=snapshot_row(period),
        contracts=[snapshot_row(row) for row in contracts],old_calculation_ids=old_ids,
        fresh_contract_ids=[row.id for row in fresh],parent_scope_id=parent_scope_id,
        native_policies=native,policy_scopes=[snapshot_row(row) for row in scopes],
        retained_psp_decision=snapshot_row(old_decision),psp_claim_context=context.proof,
        old_sources=old_sources,reconstructed_statutory=replayed,fresh_salary_sources=fresh_sources,
        disbursements=[snapshot_row(row) for row in disbursements],
        remittances=[snapshot_row(row) for row in remittances],remittance_journals=[snapshot_row(row) for row in remittance_journals],remittance_lines=[snapshot_row(row) for row in remittance_lines]))
    if data.recovery_basis is not None:
        from app.services.payroll_employment_recovery import capture_basis
        basis = await capture_basis(db, company_id=company_id, employee_id=employee_id,
            source=source, request=data)
        source = dict(source, schema='payroll-employment-expansion-source-v2', recovery_basis=basis)
    return originals,period,fresh,source

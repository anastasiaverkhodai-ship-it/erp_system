"""Reviewed, atomic tax-policy corrections for an employee payroll month.

Only new policy versions, payroll revisions and signed accrual differences are
written. Original inputs, taxes, bank payments and remittances remain intact.
The caller owns the outer transaction and its deferred database checks.
"""
from sqlalchemy import select
from app.models.payroll_tax_policy_correction import (
    PayrollTaxPolicyCorrectionRequest as Request,
    PayrollTaxPolicyCorrectionReview as Review,
)
from app.models.payroll_sick_correction_application import PayrollSickCorrectionApplication as Application, PayrollSickPayrollRevision as Revision
from app.schemas.payroll_tax_policy_correction import TaxPolicyCorrectionCreate
from app.services.payroll_mutation_guard import serialized_payroll_mutation
from app.services.payroll_tax_policy_correction_source import (
    TaxPolicyCorrectionError, canonical, source_hash, capture_tax_policy_correction_source,
)


async def validate_changes(db, *, company_id, data, period, employee_id, contract_ids):
    from app.models.employment_contract import EmploymentContract
    from app.models.payroll_tax import PayrollEmployeeTaxProfile, PayrollStatutoryBaseRule
    from app.services.payroll_tax_evidence_binding_service import require_evidence_window
    for profile in data.changes.profiles:
        if profile.employment_contract_id not in contract_ids:
            raise TaxPolicyCorrectionError('Corrected profile is outside the complete employee month')
        if profile.category=='standard':
            if profile.tax_evidence_id is not None:
                raise TaxPolicyCorrectionError('Standard profile cannot claim special evidence')
        else:
            if profile.tax_evidence_id is None:
                raise TaxPolicyCorrectionError('Corrected special profile requires verified evidence')
            await require_evidence_window(db,company_id=company_id,employee_id=employee_id,
                evidence_id=profile.tax_evidence_id,
                entitlement_type='benefit' if profile.category=='benefit_eligible' else 'exemption',
                entitlement_code=profile.benefit_code if profile.category=='benefit_eligible' else profile.exemption_code,
                effective_from=profile.effective_from,effective_to=profile.effective_to)
    for key,model in (('profiles',PayrollEmployeeTaxProfile),('rules',PayrollStatutoryBaseRule)):
        changes=getattr(data.changes,key)
        seen=[]
        for change in changes:
            if change.effective_from<period.start_date or change.effective_to>period.end_date:
                raise TaxPolicyCorrectionError('Corrected policy must be bounded by the employee payroll month')
            selector=((change.employment_contract_id,) if key=='profiles' else
                (change.component,change.employment_kind,change.tax_profile_category))
            if any(selector==old and change.effective_from<=end and start<=change.effective_to
                   for old,start,end in seen):
                raise TaxPolicyCorrectionError('Corrected policy windows overlap within the same selector')
            seen.append((selector,change.effective_from,change.effective_to))
            if change.supersedes_id is not None:
                previous=await db.scalar(select(model).where(model.company_id==company_id,model.id==change.supersedes_id))
                if previous is None:
                    raise TaxPolicyCorrectionError('Predecessor policy not found in company')
                old_selector=((previous.employment_contract_id,) if key=='profiles' else
                    (previous.component,previous.employment_kind,previous.tax_profile_category))
                if selector!=old_selector:
                    raise TaxPolicyCorrectionError('Policy predecessor has a different selector')
                if key=='profiles' and previous.employee_id!=employee_id:
                    raise TaxPolicyCorrectionError('Predecessor profile belongs to another employee')


@serialized_payroll_mutation(TaxPolicyCorrectionError)
async def request_tax_policy_correction(db, *, company_id, data, actor_id):
    data=TaxPolicyCorrectionCreate.model_validate(data)
    payload=data.model_dump(mode='json'); fingerprint=source_hash(payload)
    old=await db.scalar(select(Request).where(Request.company_id==company_id,Request.request_key==data.request_key))
    if old is not None:
        if old.fingerprint!=fingerprint or old.payload!=payload:
            raise TaxPolicyCorrectionError('Request key contains different tax policy correction')
        return old
    _,period,calculations,snapshot=await capture_tax_policy_correction_source(db,company_id=company_id,data=data)
    from app.services.payroll_psp_recalculation_service import validate_psp_recalculation_member
    await validate_psp_recalculation_member(db,company_id=company_id,data=data,snapshot=snapshot)
    await validate_changes(db,company_id=company_id,data=data,period=period,
        employee_id=snapshot['employee_id'],contract_ids={calc.employment_contract_id for calc in calculations})
    row=Request(company_id=company_id,employee_id=snapshot['employee_id'],payroll_period_id=period.id,
        calculation_id=data.calculation_id,request_key=data.request_key,fingerprint=fingerprint,
        payload=payload,source_snapshot=snapshot,source_sha256=source_hash(snapshot),
        parent_scope_id=snapshot['parent_scope_id'],created_by=actor_id)
    db.add(row);await db.flush();return row


def require_identical_earnings(original, replacement, original_lines, replacement_lines):
    for field in ('company_id','payroll_period_id','payroll_input_id','employment_contract_id','currency_code','gross_amount'):
        if getattr(original,field)!=getattr(replacement,field):
            raise TaxPolicyCorrectionError('Tax-only correction must preserve original earnings and ownership')
    def values(lines):
        return [{column.name:canonical(getattr(line,column.name)) for column in line.__table__.columns
                 if column.name not in {'id','payroll_calculation_id','created_at'}} for line in lines]
    if values(original_lines)!=values(replacement_lines):
        raise TaxPolicyCorrectionError('Tax-only correction changed immutable earning sources')


@serialized_payroll_mutation(TaxPolicyCorrectionError)
async def apply_tax_policy_correction(db, *, company_id, request_id, actor_id):
    request=await db.scalar(select(Request).where(Request.company_id==company_id,Request.id==request_id)
        .execution_options(populate_existing=True))
    if request is None:
        raise TaxPolicyCorrectionError('Tax policy correction request not found')
    if request.created_by==actor_id:
        raise TaxPolicyCorrectionError('Independent reviewer required for tax policy correction')
    review=await db.scalar(select(Review).where(Review.company_id==company_id,Review.request_id==request.id))
    if review is not None:
        if review.reviewed_by!=actor_id:
            raise TaxPolicyCorrectionError('Correction was already applied by another reviewer')
        return await db.get(Application,review.application_id)
    if request.source_snapshot.get('schema') != 'payroll-tax-policy-source-v2':
        raise TaxPolicyCorrectionError('Pending pre-PSP request requires a new request and review with native PSP provenance')
    data=TaxPolicyCorrectionCreate.model_validate(request.payload)
    if source_hash(request.payload)!=request.fingerprint or source_hash(request.source_snapshot)!=request.source_sha256:
        raise TaxPolicyCorrectionError('Tax policy request source fingerprint mismatch')
    _,period,originals,snapshot=await capture_tax_policy_correction_source(db,company_id=company_id,data=data)
    if snapshot!=request.source_snapshot or source_hash(snapshot)!=request.source_sha256:
        raise TaxPolicyCorrectionError('Payroll, policy, evidence or financial state changed since the review request')
    if (request.employee_id!=snapshot['employee_id'] or request.payroll_period_id!=period.id
            or request.parent_scope_id!=snapshot['parent_scope_id']):
        raise TaxPolicyCorrectionError('Tax policy request scope mismatch')
    from app.services.payroll_psp_recalculation_service import validate_psp_recalculation_member
    await validate_psp_recalculation_member(db,company_id=company_id,data=data,snapshot=snapshot)
    await validate_changes(db,company_id=company_id,data=data,period=period,
        employee_id=request.employee_id,contract_ids={calc.employment_contract_id for calc in originals})
    from app.services.accounting_period_service import ensure_period_open
    await ensure_period_open(company_id,data.correction_date,db)
    from app.models.payroll import PayrollCalculationLine
    from app.services.payroll_sick_financial_sources import load_financial_snapshot
    from app.services.payroll_sick_payroll_revision_service import build_sick_payroll_revision
    from app.services.payroll_statutory_service import calculate_payroll_statutory_result
    from app.services.payroll_sick_correction_application_service import snapshot_json
    from app.services.payroll_sick_correction_journal import build_sick_difference_journal
    from app.services.accounting_posting import post_journal_entry
    from app.services.payroll_accounting_service import generate_and_post_payroll_journal_entry
    from app.services.payroll_tax_policy_correction_context import (
        materialize_tax_policy_correction_policies,bind_calculation_tax_policy_scope,
    )
    async with db.begin_nested():
        # Snapshot EVERY original before the first successor changes currentness.
        before={calc.id:await load_financial_snapshot(db,company_id=company_id,calculation_id=calc.id)
                for calc in originals}
        posted={item['id']:item['journal'] is not None for item in snapshot['calculations']}
        replacements=[]
        for original in originals:
            new=await build_sick_payroll_revision(db,company_id=company_id,original=original,
                original_sick=None,replacement_sick=None,source_pairs=[],inherit_tax_policy=False,
                request_key=f'tax-policy:{request.id}:{original.id}',reason=data.reason,actor_id=actor_id)
            line_sets=[]
            for calc in (original,new):
                line_sets.append(list((await db.scalars(select(PayrollCalculationLine).where(
                    PayrollCalculationLine.company_id==company_id,PayrollCalculationLine.payroll_calculation_id==calc.id)
                    .order_by(PayrollCalculationLine.line_no))).all()))
            require_identical_earnings(original,new,*line_sets)
            replacements.append((original,new))
        app=Application(company_id=company_id,source_kind='tax_policy',original_sick_id=None,
            replacement_sick_id=None,payroll_calculation_ids=[new.id for _,new in replacements],
            source_replacements={},request_key=f'tax-policy:{request.id}',request_fingerprint=request.fingerprint,
            reason=data.reason,correction_date=data.correction_date,created_by=request.created_by)
        db.add(app);await db.flush()
        db.add(Review(company_id=company_id,request_id=request.id,application_id=app.id,
            reviewed_by=actor_id,reviewed_fingerprint=request.fingerprint,reviewed_source_sha256=request.source_sha256))
        await db.flush()
        await materialize_tax_policy_correction_policies(db,company_id=company_id,request=request,created_by=actor_id)
        for _,new in replacements:
            await bind_calculation_tax_policy_scope(db,company_id=company_id,calculation_id=new.id,scope_id=request.id)
        for _,new in replacements:
            await calculate_payroll_statutory_result(db,company_id=company_id,
                payroll_calculation_id=new.id,actor_user_id=actor_id)
        for original,new in replacements:
            after=await load_financial_snapshot(db,company_id=company_id,calculation_id=new.id)
            if any(getattr(before[original.id],field)!=getattr(after,field)
                   for field in ('gross','employer_gross','insurer_gross')):
                raise TaxPolicyCorrectionError('Tax-only correction changed earning funding shares')
            if posted[original.id]:
                journal=await build_sick_difference_journal(db,company_id=company_id,
                    replacement_calculation_id=new.id,original=before[original.id],replacement=after,
                    correction_date=data.correction_date,actor_id=actor_id,source_kind='tax_policy')
                db.add(Revision(company_id=company_id,application_id=app.id,
                    original_calculation_id=original.id,replacement_calculation_id=new.id,
                    journal_entry_id=journal.id if journal else None,
                    original_financial=snapshot_json(before[original.id]),replacement_financial=snapshot_json(after),
                    net_delta=after.net-before[original.id].net))
                await db.flush()
                if journal is not None:
                    await post_journal_entry(db,company_id,journal.id)
            else:
                await generate_and_post_payroll_journal_entry(db,company_id=company_id,
                    payroll_calculation_id=new.id,created_by=actor_id,posting_date=data.correction_date)
        from app.services.payroll_tax_policy_correction_projection import tax_policy_correction_reconciliation
        await tax_policy_correction_reconciliation(db,company_id=company_id,application_id=app.id)
        return app

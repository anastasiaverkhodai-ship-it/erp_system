"""Atomic reviewed expansion; requires its additive native SQL guards before use."""
from decimal import Decimal as D
from sqlalchemy import select,cast
from sqlalchemy.dialects.postgresql import JSONB
from app.models.payroll_employment_expansion import PayrollEmploymentExpansionRequest as Request,PayrollEmploymentExpansionReview as Review
from app.models.payroll_sick_correction_application import PayrollSickCorrectionApplication as Application,PayrollSickPayrollRevision as Revision
from app.models.payroll import PayrollCalculation,PayrollCalculationLine
from app.schemas.payroll_employment_expansion import EmploymentExpansionCreate
from app.services.payroll_mutation_guard import serialized_payroll_mutation
from app.services.payroll_employment_expansion_fresh import EmploymentExpansionError as Error,_materialize_reviewed_fresh_input
from app.services.payroll_employment_expansion_source import capture_employment_expansion
from app.services.payroll_tax_policy_correction_source import canonical,source_hash


@serialized_payroll_mutation(Error)
async def request_employment_expansion(db,*,company_id,data,actor_id):
    data=EmploymentExpansionCreate.model_validate(data)
    payload=data.model_dump(mode='json');fingerprint=source_hash(payload)
    previous=await db.scalar(select(Request).where(Request.company_id==company_id,Request.request_key==data.request_key))
    if previous is not None:
        if previous.created_by!=actor_id or previous.payload!=payload or previous.fingerprint!=fingerprint:
            raise Error('Employment expansion request key already identifies different data')
        return previous
    _,period,_,source=await capture_employment_expansion(db,company_id=company_id,data=data)
    row=Request(company_id=company_id,employee_id=source['employee_id'],payroll_period_id=period.id,
        calculation_id=data.calculation_id,request_key=data.request_key,payload=payload,fingerprint=fingerprint,
        source_snapshot=source,source_sha256=source_hash(source),created_by=actor_id)
    db.add(row);await db.flush();return row


async def _review(db,*,company_id,request_id):
    request=await db.scalar(select(Request).where(Request.company_id==company_id,Request.id==request_id)
        .execution_options(populate_existing=True))
    if request is None:raise Error('Employment expansion request not found')
    review=await db.scalar(select(Review).where(Review.company_id==company_id,Review.request_id==request.id))
    if (source_hash(request.payload)!=request.fingerprint or source_hash(request.source_snapshot)!=request.source_sha256):
        raise Error('Employment expansion immutable request hash mismatch')
    application=None
    if review is not None:
        application=await db.scalar(select(Application).where(Application.company_id==company_id,Application.id==review.application_id))
        if (review.reviewed_by==request.created_by or review.reviewed_fingerprint!=request.fingerprint
                or review.reviewed_source_sha256!=request.source_sha256 or application is None
                or application.source_kind!='employment' or application.created_by!=request.created_by
                or application.request_fingerprint!=request.fingerprint):
            raise Error('Employment expansion independent review does not match native application')
    return request,review,application


@serialized_payroll_mutation(Error)
async def apply_employment_expansion(db,*,company_id,request_id,actor_id):
    request,review,application=await _review(db,company_id=company_id,request_id=request_id)
    if actor_id==request.created_by:raise Error('Independent employment expansion reviewer required')
    if review is not None:
        if review.reviewed_by!=actor_id:raise Error('Employment expansion was reviewed by another actor')
        return application
    data=EmploymentExpansionCreate.model_validate(request.payload)
    originals,period,fresh_contracts,source=await capture_employment_expansion(db,company_id=company_id,data=data)
    if source!=request.source_snapshot or source_hash(source)!=request.source_sha256:
        raise Error('Native employment, income, claim, policy or settlement facts changed since request')
    from app.services.accounting_period_service import ensure_period_open
    from app.services.payroll_sick_financial_sources import load_financial_snapshot
    from app.services.payroll_sick_payroll_revision_service import build_sick_payroll_revision
    from app.services.payroll_calculation_service import calculate_payroll_input
    from app.services.payroll_tax_policy_correction_service import require_identical_earnings
    from app.services.payroll_tax_policy_correction_context import bind_calculation_tax_policy_scope
    from app.services.payroll_statutory_service import calculate_payroll_statutory_result
    from app.services.payroll_sick_correction_application_service import snapshot_json
    from app.services.payroll_sick_correction_journal import build_sick_difference_journal
    from app.services.payroll_accounting_service import generate_and_post_payroll_journal_entry
    from app.services.accounting_posting import post_journal_entry
    await ensure_period_open(company_id,data.correction_date,db)
    async with db.begin_nested():
        before={calc.id:await load_financial_snapshot(db,company_id=company_id,calculation_id=calc.id) for calc in originals}
        fresh=[];replacements=[]
        proofs={item['employment_contract_id']:item for item in source['fresh_salary_sources']}
        for contract in fresh_contracts:
            proof=proofs[contract.id]
            source_input=await _materialize_reviewed_fresh_input(db,company_id=company_id,period=period,
                contract=contract,proof=proof,actor_id=actor_id)
            calculation=await calculate_payroll_input(db,company_id=company_id,payroll_input_id=source_input.id,
                calculated_by=actor_id,minimum_wage_context=proof['minimum_wage_context'])
            fresh.append(calculation)
        for original in originals:
            replacement=await build_sick_payroll_revision(db,company_id=company_id,original=original,
                original_sick=None,replacement_sick=None,source_pairs=[],
                request_key=f'employment:{request.id}:{original.id}',reason=data.reason,actor_id=actor_id)
            sets=[]
            for calc in (original,replacement):
                sets.append(list((await db.scalars(select(PayrollCalculationLine).where(PayrollCalculationLine.company_id==company_id,
                    PayrollCalculationLine.payroll_calculation_id==calc.id).order_by(PayrollCalculationLine.line_no))).all()))
            require_identical_earnings(original,replacement,*sets)
            replacements.append((original,replacement))
        outputs=sorted([row for _,row in replacements]+fresh,key=lambda row:row.id)
        members=dict(schema='payroll-employment-expansion-output-v1',
            replacements=[dict(original_calculation_id=old.id,replacement_calculation_id=new.id) for old,new in replacements],
            fresh=[dict(employment_contract_id=row.employment_contract_id,payroll_input_id=row.payroll_input_id,
                payroll_calculation_id=row.id) for row in fresh],calculation_ids=[row.id for row in outputs])
        application=Application(company_id=company_id,source_kind='employment',original_sick_id=None,
            replacement_sick_id=None,payroll_calculation_ids=[row.id for row in outputs],source_replacements={},
            request_key=f'employment:{request.id}',request_fingerprint=request.fingerprint,reason=data.reason,
            correction_date=data.correction_date,created_by=request.created_by)
        db.add(application);await db.flush()
        db.add(Review(company_id=company_id,request_id=request.id,application_id=application.id,output_members=members,
            reviewed_fingerprint=request.fingerprint,reviewed_source_sha256=request.source_sha256,reviewed_by=actor_id))
        await db.flush()
        if source['parent_scope_id'] is not None:
            for calc in fresh:
                await bind_calculation_tax_policy_scope(db,company_id=company_id,calculation_id=calc.id,scope_id=source['parent_scope_id'])
        for calc in outputs:
            await calculate_payroll_statutory_result(db,company_id=company_id,payroll_calculation_id=calc.id,actor_user_id=actor_id)
        for old,new in replacements:
            after=await load_financial_snapshot(db,company_id=company_id,calculation_id=new.id)
            if after.personal_income_tax > before[old.id].personal_income_tax and data.recovery_basis is None:
                raise Error('EMPLOYMENT_PIT_UNDERPAYMENT_REQUIRES_NATIVE_RECOVERY_ADAPTER')
            journal=await build_sick_difference_journal(db,company_id=company_id,replacement_calculation_id=new.id,
                original=before[old.id],replacement=after,correction_date=data.correction_date,actor_id=actor_id,source_kind='employment')
            db.add(Revision(company_id=company_id,application_id=application.id,original_calculation_id=old.id,
                replacement_calculation_id=new.id,journal_entry_id=journal.id if journal else None,
                original_financial=snapshot_json(before[old.id]),replacement_financial=snapshot_json(after),
                net_delta=after.net-before[old.id].net))
            await db.flush()
            if journal is not None:await post_journal_entry(db,company_id,journal.id)
        for calc in fresh:
            await generate_and_post_payroll_journal_entry(db,company_id=company_id,payroll_calculation_id=calc.id,
                created_by=actor_id,posting_date=data.correction_date)
        if data.recovery_basis is not None:
            from app.services.payroll_employment_recovery import recognize_debt
            await recognize_debt(db, company_id=company_id, request=request, actor_id=actor_id)
        # Only the actual later collection event can settle the employee debt.
        return application


async def reviewed_employment_claim_selection(db,*,company_id,calculations,claim_context):
    ids={row.id for row in calculations}
    if not ids:return None
    applications=list((await db.scalars(select(Application).where(Application.company_id==company_id,
        Application.source_kind=='employment',cast(Application.payroll_calculation_ids,JSONB).contains([min(ids)])))).all())
    if not applications:return None
    if len(applications)!=1:raise Error('Ambiguous employment expansion application')
    application=applications[0]
    review=await db.scalar(select(Review).where(Review.company_id==company_id,Review.application_id==application.id))
    if review is None:raise Error('Employment expansion lacks independent review')
    request,review,verified=await _review(db,company_id=company_id,request_id=review.request_id)
    if (set(application.payroll_calculation_ids)!=ids or review.output_members.get('calculation_ids')!=sorted(ids)
            or request.source_snapshot['psp_claim_context']!=canonical(claim_context)
            or any(row.company_id!=company_id or row.payroll_period_id!=request.payroll_period_id for row in calculations)):
        raise Error('Employment expansion PSP context/output differs from reviewed source')
    return dict(mode='reviewed_employment',employment_expansion_request_id=request.id,
        employment_expansion_review_id=review.id,reviewed_source_sha256=request.source_sha256)


async def require_reviewed_fresh_tax_scope_origin(db,*,company_id,calculation,scope):
    rows=(await db.execute(select(Request,Review,Application).join(Review,
        (Review.company_id==Request.company_id)&(Review.request_id==Request.id)).join(Application,
        (Application.company_id==Review.company_id)&(Application.id==Review.application_id)).where(
        Request.company_id==company_id,Request.employee_id==scope.employee_id,Request.payroll_period_id==scope.payroll_period_id,
        Application.source_kind=='employment',cast(Application.payroll_calculation_ids,JSONB).contains([calculation.id])))).all()
    if not rows:return False
    if len(rows)!=1:raise Error('Ambiguous reviewed fresh tax-scope origin')
    request,review,application=rows[0]
    await _review(db,company_id=company_id,request_id=request.id)
    matches=[row for row in review.output_members['fresh'] if row['payroll_calculation_id']==calculation.id]
    if (len(matches)!=1 or request.source_snapshot['parent_scope_id']!=scope.id or calculation.revision!=1
            or matches[0]['employment_contract_id']!=calculation.employment_contract_id
            or matches[0]['payroll_input_id']!=calculation.payroll_input_id):
        raise Error('Fresh historical tax scope lacks exact independently reviewed employment expansion')
    return True

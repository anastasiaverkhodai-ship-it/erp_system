"""One append-only classification path for fresh and historical frozen wages."""
from datetime import date
from decimal import Decimal as D
from sqlalchemy import select,text
from app.models.payroll import PayrollCalculation as Calculation,PayrollCalculationLine as Line,PayrollPeriod as Period
from app.models.employment_contract import EmploymentContract as Contract
from app.models.payroll_income_dates import PayrollIncomeDateRequest as DateRequest,PayrollIncomeDateApproval as DateApproval
from app.services.payroll_mutation_guard import serialized_payroll_mutation
from app.services.payroll_tax_policy_correction_source import canonical,snapshot_row,source_hash
from app.services.idempotency_fingerprint_service import generate_request_fingerprint
from app.schemas.payroll_income_dates import IncomeDateRequestCreate
from app.models.payroll_income_classification import PayrollIncomeClassificationRequest as Request,PayrollIncomeClassificationReview as Review
from app.schemas.payroll_income_classification import IncomeClassificationCreate
from app.services.payroll_income_classification_proof import IncomeClassificationError as Error,native_wage_classification,validate_signed_dates,validate_frozen_classification


# The same exact lineage predicate is used by SQL, not merely a caller flag.
LINEAGE_SQL="""WITH RECURSIVE lineage AS (
 SELECT l.id,l.payroll_calculation_id,ARRAY[l.id] AS visited,0 AS depth
 FROM payroll_calculation_lines l WHERE l.company_id=:company AND l.id=:line
 UNION ALL
 SELECT p.id,p.payroll_calculation_id,a.visited||p.id,a.depth+1 FROM lineage a
 JOIN payroll_calculation_lines n ON n.company_id=:company AND n.id=a.id
 JOIN payroll_calculations nc ON nc.company_id=n.company_id AND nc.id=n.payroll_calculation_id
 JOIN payroll_corrections link ON link.company_id=n.company_id AND link.replacement_payroll_calculation_id=nc.id
 JOIN payroll_calculations pc ON pc.company_id=link.company_id AND pc.id=link.original_payroll_calculation_id
   AND pc.payroll_period_id=nc.payroll_period_id AND pc.employment_contract_id=nc.employment_contract_id
   AND pc.payroll_input_id=nc.payroll_input_id AND pc.currency_code=nc.currency_code AND pc.revision=nc.revision-1
   AND pc.minimum_wage_assessment::jsonb#>'{request,manual_adjustment_category}' IS NOT DISTINCT FROM nc.minimum_wage_assessment::jsonb#>'{request,manual_adjustment_category}'
   AND pc.minimum_wage_assessment::jsonb#>'{request,manual_adjustment_reference}' IS NOT DISTINCT FROM nc.minimum_wage_assessment::jsonb#>'{request,manual_adjustment_reference}'
 JOIN payroll_calculation_lines p ON p.company_id=pc.company_id AND p.payroll_calculation_id=pc.id
   AND p.line_type='manual_adjustment' AND n.line_type='manual_adjustment'
   AND p.amount=n.amount AND p.currency_code=n.currency_code
   AND p.quantity IS NOT DISTINCT FROM n.quantity AND p.rate IS NOT DISTINCT FROM n.rate
   AND p.description IS NOT DISTINCT FROM n.description
   AND p.source_effective_from IS NOT DISTINCT FROM n.source_effective_from
   AND p.source_effective_to IS NOT DISTINCT FROM n.source_effective_to
 WHERE NOT p.id=ANY(a.visited)
   AND (SELECT count(*) FROM payroll_calculation_lines x WHERE x.company_id=:company AND x.payroll_calculation_id=pc.id AND x.line_type='manual_adjustment')=1
   AND (SELECT count(*) FROM payroll_calculation_lines x WHERE x.company_id=:company AND x.payroll_calculation_id=nc.id AND x.line_type='manual_adjustment')=1
) SELECT id,depth FROM lineage ORDER BY depth"""


async def line_ancestry(db,*,company_id,line_id):
    return list((await db.execute(text(LINEAGE_SQL),dict(company=company_id,line=line_id))).all())


async def _native(db,*,company_id,line_id):
    line=await db.scalar(select(Line).where(Line.company_id==company_id,Line.id==line_id)
                         .execution_options(populate_existing=True))
    if line is None or line.line_type!='manual_adjustment':
        raise Error('Company-scoped native manual earning required')
    calc=await db.get(Calculation,line.payroll_calculation_id,populate_existing=True)
    period=await db.get(Period,calc.payroll_period_id,populate_existing=True)
    contract=await db.get(Contract,calc.employment_contract_id,populate_existing=True)
    if (calc.company_id!=company_id or period.company_id!=company_id or contract.company_id!=company_id
            or calc.currency_code!='UAH' or line.currency_code!='UAH'):
        raise Error('Classification source ownership or currency mismatch')
    native_wage_classification(calc)
    return line,calc,period,contract


async def _existing_dates(db,*,company_id,line):
    for ancestor_id,depth in await line_ancestry(db,company_id=company_id,line_id=line.id):
        approval=await db.scalar(select(DateApproval).where(DateApproval.company_id==company_id,DateApproval.line_id==ancestor_id))
        if approval is None:continue
        request=await db.scalar(select(DateRequest).where(DateRequest.company_id==company_id,DateRequest.id==approval.request_id))
        if (request is None or request.line_id!=ancestor_id or approval.reviewed_by==request.created_by
                or generate_request_fingerprint(request.payload)!=request.fingerprint):
            raise Error('Existing income dates lack their exact independent native proof')
        data=IncomeDateRequestCreate.model_validate(request.payload)
        if data.line_id!=ancestor_id:raise Error('Existing income dates refer to another line')
        return {part.income_date:part.amount for part in data.dates},dict(mode='approved_income_dates',
            source_line_id=ancestor_id,request=snapshot_row(request),approval=snapshot_row(approval))
    return None,None


async def capture_classification_source(db,*,company_id,data):
    line,calc,period,contract=await _native(db,company_id=company_id,line_id=data.line_id)
    # A later approval must not replace the classification already inherited by
    # an unchanged source or invalidate an existing frozen monthly decision.
    ancestry=[identifier for identifier,_ in await line_ancestry(db,company_id=company_id,line_id=line.id)]
    if await db.scalar(select(Review.id).where(Review.company_id==company_id,Review.line_id.in_(ancestry)).limit(1)):
        raise Error('Unchanged earning already has an immutable classification; retain its approved proof')
    approved,proof=await _existing_dates(db,company_id=company_id,line=line)
    supplied=None if data.dates is None else {part.income_date:part.amount for part in data.dates}
    if approved is not None:
        if supplied is not None and supplied!=approved:
            raise Error('Classification cannot replace independently approved earning dates')
        days=approved
    else:
        if supplied is None:raise Error('Provide actual dated earning evidence or existing approved earning dates')
        days=supplied;proof=dict(mode='reviewed_inline')
    validate_signed_dates(line,period,contract,days)
    source=dict(schema='payroll-income-classification-source-v1',company_id=company_id,
        employee_id=contract.employee_id,payroll_period_id=period.id,line_id=line.id,
        earning_line=snapshot_row(line),calculation=snapshot_row(calc),period=snapshot_row(period),
        contract=snapshot_row(contract),minimum_wage_classification=native_wage_classification(calc),
        dates=[dict(income_date=day,amount=amount) for day,amount in sorted(days.items())],date_evidence=proof)
    return canonical(source)


@serialized_payroll_mutation(Error)
async def request_income_classification(db,*,company_id,data,actor_id):
    data=IncomeClassificationCreate.model_validate(data)
    payload=data.model_dump(mode='json');fingerprint=source_hash(payload)
    existing=await db.scalar(select(Request).where(Request.company_id==company_id,Request.request_key==data.request_key))
    if existing is not None:
        if existing.payload!=payload or existing.fingerprint!=fingerprint:
            raise Error('Classification key belongs to different documentary evidence')
        return existing
    source=await capture_classification_source(db,company_id=company_id,data=data)
    row=Request(company_id=company_id,employee_id=source['employee_id'],payroll_period_id=source['payroll_period_id'],
        line_id=data.line_id,request_key=data.request_key,payload=payload,fingerprint=fingerprint,
        source_snapshot=source,source_sha256=source_hash(source),created_by=actor_id)
    db.add(row);await db.flush();return row


@serialized_payroll_mutation(Error)
async def review_income_classification(db,*,company_id,request_id,actor_id):
    request=await db.scalar(select(Request).where(Request.company_id==company_id,Request.id==request_id))
    if request is None:raise Error('Income classification request not found')
    if request.created_by==actor_id:raise Error('Independent income classification reviewer required')
    existing=await db.scalar(select(Review).where(Review.company_id==company_id,Review.line_id==request.line_id))
    if existing is not None:
        if existing.request_id!=request.id or existing.reviewed_by!=actor_id:
            raise Error('This frozen income already has another independent classification review')
        return existing
    data=IncomeClassificationCreate.model_validate(request.payload)
    source=await capture_classification_source(db,company_id=company_id,data=data)
    if (source_hash(request.payload)!=request.fingerprint or source_hash(request.source_snapshot)!=request.source_sha256
            or source!=request.source_snapshot):
        raise Error('Native classification source changed before independent review')
    row=Review(company_id=company_id,request_id=request.id,line_id=request.line_id,reviewed_by=actor_id,
        reviewed_fingerprint=request.fingerprint,reviewed_source_sha256=request.source_sha256)
    db.add(row);await db.flush();return row


async def approved_income_classification(db,*,company_id,line,required=True):
    """Returns signed dates and native proof, including unchanged predecessor IDs."""
    ancestry=await line_ancestry(db,company_id=company_id,line_id=line.id)
    for ancestor_id,depth in ancestry:
        review=await db.scalar(select(Review).where(Review.company_id==company_id,Review.line_id==ancestor_id))
        if review is None:continue
        request=await db.scalar(select(Request).where(Request.company_id==company_id,Request.id==review.request_id))
        if request is None:raise Error('Classification review has no native request')
        current,calc,period,contract=await _native(db,company_id=company_id,line_id=line.id)
        validate_frozen_classification(request,review,current,calc)
        if (request.line_id!=ancestor_id or request.employee_id!=contract.employee_id
                or request.payroll_period_id!=period.id or source_hash(request.payload)!=request.fingerprint
                or source_hash(request.source_snapshot)!=request.source_sha256):
            raise Error('Classification source identity or fingerprints differ')
        original,original_calc,_,_=await _native(db,company_id=company_id,line_id=ancestor_id)
        snapshot=request.source_snapshot
        if snapshot_row(original)!=snapshot['earning_line'] or snapshot_row(original_calc)!=snapshot['calculation']:
            raise Error('Approved classification no longer matches its frozen earning source')
        data=IncomeClassificationCreate.model_validate(request.payload)
        days={date.fromisoformat(item['income_date']):D(item['amount']) for item in snapshot['dates']}
        validate_signed_dates(current,period,contract,days)
        existing,_=await _existing_dates(db,company_id=company_id,line=current)
        if existing is not None and existing!=days:
            raise Error('Date-only evidence conflicts with reviewed income classification')
        proof=canonical(dict(schema='payroll-reviewed-income-classification-v1',request=snapshot_row(request),
            review=snapshot_row(review),lineage_ids=[identifier for identifier,level in ancestry if level<=depth]))
        return days,proof
    if required:raise Error('Manual adjustment requires independently reviewed ordinary-salary classification')
    return None

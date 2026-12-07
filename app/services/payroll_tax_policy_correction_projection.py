"""Read-only gross-to-taxable-base evidence for reviewed tax corrections.

This explicit bridge keeps earned gross, PSP, USC minimum/maximum adjustments,
exempt income and actual tax separate. It is an internal reconciliation, never
an approval of official D1/4DF mappings or permission to file a return.
"""
from collections import defaultdict
from decimal import Decimal as D, ROUND_HALF_UP
from sqlalchemy import select
from app.models.employment_contract import EmploymentContract
from app.models.payroll import PayrollCalculation, PayrollCalculationLine
from app.models.payroll_correction import PayrollCorrection
from app.models.payroll_statutory import PayrollStatutoryResult as Result, PayrollStatutoryResultLine as Line, PayrollStatutoryLineSource as Source, PayrollDatedStatutorySeal as Seal
from app.models.payroll_tax_policy_correction import PayrollTaxPolicyCorrectionRequest as Request, PayrollTaxPolicyCorrectionReview as Review
from app.models.payroll_sick_correction_application import PayrollSickCorrectionApplication as Application
from app.services.payroll_tax_policy_correction_source import TaxPolicyCorrectionError as Error, canonical, snapshot_row, source_hash

COMPONENTS={'personal_income_tax','military_levy','unified_social_contribution'}


def reconcile_base_bridge(rows):
    """Verify source gross and base adjustments, then cumulative money rounding."""
    totals=defaultdict(lambda:dict(gross=D(0),benefit=D(0),floor_addition=D(0),
        ceiling_reduction=D(0),excluded=D(0),taxable_base=D(0),tax=D(0)))
    running=defaultdict(lambda:D(0));previous=defaultdict(lambda:D(0));usc=[];output=[]
    for row in rows:
        component=row['component']
        if component not in COMPONENTS:
            raise Error('Unsupported statutory component in tax correction bridge')
        gross=D(row['gross_base_amount']);base=D(row['base_amount']);benefit=D(row['benefit_amount_applied'])
        rate=D(row['rate']);tax=D(row['amount'])
        if any(not value.is_finite() or value<0 for value in (gross,base,benefit,rate,tax)) or rate>1:
            raise Error('Invalid amounts in tax correction base bridge')
        source_gross=sum((D(source['source_amount']) for source in row['sources']),D(0))
        if source_gross!=gross:
            raise Error('Earned source gross differs from statutory gross base')
        excluded=gross if row['exemption_applied'] or row.get('severance') and component=='unified_social_contribution' else D(0)
        floor_addition=D(0);ceiling_reduction=D(0)
        if excluded:
            if base or benefit:
                raise Error('Excluded income cannot retain taxable base or PSP')
        elif component=='personal_income_tax':
            if benefit>gross or base!=gross-benefit:
                raise Error('PSP deduction does not reconcile gross to PIT base')
        elif component=='military_levy':
            if benefit or base!=gross:
                raise Error('PSP or USC adjustments cannot reduce military levy')
        else:
            if benefit:
                raise Error('PSP cannot reduce USC base')
            floor_addition=max(D(0),base-gross)
            ceiling_reduction=max(D(0),gross-base)
            if floor_addition and row['minimum_base_amount_applied'] is None:
                raise Error('USC extra base has no applied monthly minimum')
            if ceiling_reduction and row['maximum_base_amount_applied'] is None:
                raise Error('USC reduced base has no applied monthly maximum')
            usc.append((row,gross,base,floor_addition))
        if gross-benefit+floor_addition-ceiling_reduction-excluded!=base:
            raise Error('Gross to taxable base bridge does not balance')
        key=(component,rate);running[key]+=base
        rounded=(running[key]*rate).quantize(D('.01'),rounding=ROUND_HALF_UP)
        if tax!=rounded-previous[key]:
            raise Error('Statutory tax does not reconcile to cumulative component rounding')
        previous[key]=rounded
        values=dict(gross=gross,benefit=benefit,floor_addition=floor_addition,
            ceiling_reduction=ceiling_reduction,excluded=excluded,taxable_base=base,tax=tax)
        for field,value in values.items():totals[component][field]+=value
        output.append(dict(row,bridge=values))
    if usc:
        minima={D(row['minimum_base_amount_applied']) for row,_,_,_ in usc if row['minimum_base_amount_applied'] is not None}
        maxima={D(row['maximum_base_amount_applied']) for row,_,_,_ in usc if row['maximum_base_amount_applied'] is not None}
        if len(minima)>1 or len(maxima)>1:
            raise Error('Conflicting employee-month USC limits in correction evidence')
        gross=sum((item[1] for item in usc),D(0));floor=next(iter(minima),D(0));ceiling=next(iter(maxima),None)
        expected=max(gross,floor) if gross>0 else D(0)
        if ceiling is not None:expected=min(expected,ceiling)
        if sum((item[2] for item in usc),D(0))!=expected:
            raise Error('Employee-month USC base does not reconcile once to its limits')
        if sum(item[3]>0 for item in usc)>1:
            raise Error('Employee-month USC floor is consumed more than once')
    return canonical(dict(rows=output,totals=dict(totals)))


async def tax_policy_correction_reconciliation(db, *, company_id, application_id):
    app=await db.scalar(select(Application).where(Application.company_id==company_id,
        Application.id==application_id,Application.source_kind=='tax_policy'))
    review=await db.scalar(select(Review).where(Review.company_id==company_id,Review.application_id==application_id))
    request=None if review is None else await db.get(Request,review.request_id)
    if (app is None or request is None or request.company_id!=company_id
            or review.reviewed_by==request.created_by or app.created_by!=request.created_by
            or app.request_fingerprint!=request.fingerprint or review.reviewed_fingerprint!=request.fingerprint
            or review.reviewed_source_sha256!=request.source_sha256
            or source_hash(request.source_snapshot)!=request.source_sha256):
        raise Error('Tax correction reconciliation requires exact independent source review')
    originals={item['id']:item for item in request.source_snapshot['calculations']}
    if set(originals)!=set(request.source_snapshot['calculation_ids']):
        raise Error('Reviewed tax correction source membership mismatch')
    contracts={item['id']:item for item in request.source_snapshot['contracts']}
    old_rows=[];new_rows=[];pairs=[]
    ordering=lambda item:(contracts[item['employment_contract_id']]['employment_kind']!='primary',item['employment_contract_id'])
    for old in sorted(originals.values(),key=ordering):
        saved=await db.scalar(select(Result).where(Result.company_id==company_id,
            Result.payroll_calculation_id==old['id']))
        if saved is None or snapshot_row(saved)!=old['statutory']['header']:
            raise Error('Original statutory snapshot changed after tax correction review')
        saved_lines=list((await db.scalars(select(Line).where(Line.company_id==company_id,
            Line.payroll_statutory_result_id==saved.id).order_by(Line.id))).all())
        if [snapshot_row(line) for line in saved_lines]!=old['statutory']['lines']:
            raise Error('Original statutory source rows changed after tax correction review')
        link=await db.scalar(select(PayrollCorrection).where(PayrollCorrection.company_id==company_id,
            PayrollCorrection.original_payroll_calculation_id==old['id']))
        if link is None or link.replacement_payroll_calculation_id not in app.payroll_calculation_ids:
            raise Error('Tax correction payroll replacement membership mismatch')
        new=await db.get(PayrollCalculation,link.replacement_payroll_calculation_id)
        if new is None or new.company_id!=company_id:
            raise Error('Tax correction replacement is missing')
        if new.gross_amount!=D(old['gross_amount']) or new.employment_contract_id!=old['employment_contract_id']:
            raise Error('Tax correction replaced earnings instead of only policy')
        pairs.append(dict(original_calculation_id=old['id'],replacement_calculation_id=new.id))
        old_income={line['id']:line for line in old['lines']}
        for proof in old['reconstructed_plan']:
            kinds={old_income[source['payroll_calculation_line_id']]['line_type'] for source in proof['sources']}
            if 'severance' in kinds and len(kinds)!=1:
                raise Error('Severance and wage sources must remain separately classified')
            old_rows.append(dict(proof,payroll_calculation_id=old['id'],severance=kinds=={'severance'}))
        result=await db.scalar(select(Result).where(Result.company_id==company_id,Result.payroll_calculation_id==new.id))
        if result is None or await db.scalar(select(Seal.payroll_statutory_result_id).where(Seal.company_id==company_id,
                Seal.payroll_statutory_result_id==result.id)) is None:
            raise Error('Corrected statutory result must have its immutable dated source seal')
        lines=list((await db.scalars(select(Line).where(Line.company_id==company_id,
            Line.payroll_statutory_result_id==result.id).order_by(Line.line_no))).all())
        for line in lines:
            source_rows=(await db.execute(select(Source,PayrollCalculationLine).join(PayrollCalculationLine,
                (PayrollCalculationLine.company_id==Source.company_id)&(PayrollCalculationLine.id==Source.payroll_calculation_line_id))
                .where(Source.company_id==company_id,Source.statutory_line_id==line.id).order_by(Source.id))).all()
            if not source_rows or any(income.payroll_calculation_id!=new.id for source,income in source_rows):
                raise Error('Corrected statutory source belongs to another payroll revision')
            kinds={income.line_type for source,income in source_rows}
            if 'severance' in kinds and len(kinds)!=1:
                raise Error('Severance sources require separate tax classification')
            new_rows.append(dict(snapshot_row(line),payroll_calculation_id=new.id,
                sources=[snapshot_row(source) for source,income in source_rows],severance=kinds=={'severance'}))
    if {pair['replacement_calculation_id'] for pair in pairs}!=set(app.payroll_calculation_ids):
        raise Error('Tax correction contains unreviewed replacement calculations')
    old_bridge=reconcile_base_bridge(old_rows);new_bridge=reconcile_base_bridge(new_rows)
    delta={component:{field:str(D(new_bridge['totals'].get(component,{}).get(field,'0'))-
        D(old_bridge['totals'].get(component,{}).get(field,'0'))) for field in
        ('gross','benefit','floor_addition','ceiling_reduction','excluded','taxable_base','tax')}
        for component in sorted(COMPONENTS)}
    return dict(schema='payroll-tax-policy-base-bridge-v1',status='INTERNAL_RECONCILED',
        company_id=company_id,payroll_period_id=request.payroll_period_id,application_id=app.id,
        source_request_id=request.id,source_sha256=request.source_sha256,reviewed_by=review.reviewed_by,
        pairs=pairs,original=old_bridge,replacement=new_bridge,delta=delta,official_generation='BLOCKED')

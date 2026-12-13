"""Authenticate residual gross/tax against real earning and payment sources."""
from decimal import Decimal as D
from sqlalchemy import select
from app.models.payroll import PayrollCalculation,PayrollCalculationLine,PayrollPeriod
from app.models.payroll_paid_income import PayrollPaidIncome
from app.models.payroll_disbursement import PayrollDisbursement
from app.services.payroll_paid_income_calculation import PaidIncomeError,money
from app.services.payroll_tax_policy_correction_source import canonical,snapshot_row
from app.services.payroll_sick_financial_sources import sick_settlement_chain
from app.services.payroll_paid_income_components import load_component_sources,component_evidence
from app.services.payroll_psp_recovery_paid_plan import recovery_paid_residual


def debt_earning_target(case, review, chain, *, collection=None, authority=None, prior=()):
    """Retain every signed correction, with no assumed payment ordering."""
    targets = []
    principal = D(0)
    seen = set()
    for member in case.source_snapshot['members']:
        for revision in member['revisions']:
            delta = (money(revision['replacement_financial']['personal_income_tax'])
                     - money(revision['original_financial']['personal_income_tax']))
            if not delta:
                continue
            if revision['id'] in seen:
                raise PaidIncomeError('Multi-target recovery has a duplicate revision')
            seen.add(revision['id'])
            principal += delta
            targets.append(dict(revision_id=revision['id'],
                original_calculation_id=revision['original_calculation_id'],
                replacement_calculation_id=revision['replacement_calculation_id'],
                payroll_period_id=member['request']['payroll_period_id'],
                principal_assessed=format(delta, '.2f'),
                same_income=revision['replacement_calculation_id'] in chain))
    if not targets or principal <= 0 or principal != money(case.principal_amount):
        raise PaidIncomeError('Multi-target recovery must reconcile to the complete reviewed debt')
    common = dict(case_id=case.id, review_id=review.id,
                  actual_withholding_evidence_ids=case.payload['actual_withholding_evidence_ids'])
    split = (authority or {}).get('allocation')
    mixed = len(targets) > 1 and any(item['same_income'] for item in targets)
    if split is not None and not mixed:
        raise PaidIncomeError('Reviewed split cannot be applied to another income')
    if len(targets) == 1:
        return dict(common, **targets[0])
    if mixed:
        # Exact allocations only. Never infer priority by member order. Any
        # active earlier principal would need its own reviewed per-target
        # history, so a net prior collection cannot fund this pathway.
        reversed_ids = {row['reverses_id'] for row in prior if row['kind'] == 'reversal'}
        if (not collection or not split or case.kind != 'pcu_169_4_4'
                or split['case_id'] != case.id or split['income_calculation_id'] != chain[0]
                or split['collection_date'] != str(collection['collection_date'])
                or money(collection['penalty']) != 0
                or any(row['kind'] == 'withholding' and row['id'] not in reversed_ids
                       and money(row['principal_amount']) > 0 for row in prior)):
            raise PaidIncomeError('Multi-target recovery requires a fresh reviewed allocation for this income')
        items = split['revisions']
        by_id = {row['revision_id']: money(row['principal']) for row in items}
        if (len(items) != len(by_id) or set(by_id) != seen
                or sum(by_id.values(), D(0)) != money(collection['principal'])
                or any(not 0 <= by_id[t['revision_id']] <= money(t['principal_assessed']) for t in targets)):
            raise PaidIncomeError('Reviewed split must match every positive revision and the collected principal')
        own = D(0)
        for t in targets:
            amount = by_id[t['revision_id']]
            t['principal_collected'] = format(amount, '.2f')
            if t['same_income']:
                own += amount
        return dict(common, scope='reviewed_mixed_earnings_v1', revisions=targets,
                    principal_assessed=format(principal, '.2f'), same_income=True,
                    own_principal=format(own, '.2f'))
    # The other-earnings route retains the net batch and makes no claim
    # about the order in which old months are extinguished.
    return dict(common, scope='other_earnings_batch_v1', revisions=targets,
                principal_assessed=format(principal, '.2f'), same_income=False)


async def _remap_slices(db,*,company_id,calculation,old_calculation_id,slices,current_sources):
    """Only identical native earnings may carry prior component settlement."""
    old_lines=list((await db.scalars(select(PayrollCalculationLine).where(PayrollCalculationLine.company_id==company_id,
        PayrollCalculationLine.payroll_calculation_id==old_calculation_id))).all())
    new_lines=list((await db.scalars(select(PayrollCalculationLine).where(PayrollCalculationLine.company_id==company_id,
        PayrollCalculationLine.payroll_calculation_id==calculation.id))).all())
    old_by_id={line.id:line for line in old_lines};new_by_no={line.line_no:line for line in new_lines}
    ignored={'id','company_id','payroll_calculation_id','created_at'}
    columns=[column.name for column in PayrollCalculationLine.__table__.columns if column.name not in ignored]
    mapped=[];lineage=[]
    for part in slices:
        old=old_by_id.get(part['calculation_line_id']);new=new_by_no.get(old.line_no) if old else None
        if old is None or new is None or any(getattr(old,k)!=getattr(new,k) for k in columns):
            raise PaidIncomeError('Changed earning source requires coordinated historical paid-component allocation')
        candidates=[source for source in current_sources if source['calculation_line_id']==new.id
            and all(part.get(k)==source[k] for k in ('accrual_month','income_type','funding','provenance'))]
        if len(candidates)!=1:
            raise PaidIncomeError('Prior earning component cannot be uniquely bound to unchanged current source')
        mapped.append(dict(candidates[0],gross=part['gross']))
        lineage.append(dict(original_line_id=old.id,current_line_id=new.id,line_no=new.line_no,
            original_calculation_id=old_calculation_id,current_calculation_id=calculation.id))
    return mapped,lineage


def verify_prior_payment_after_advance(*, payment_body, previous, allocation, advance_slices):
    """Match the prior V1 settlement to its independently reloaded advance."""
    source = dict(advance_id=previous['advance_id'], journal_id=previous['journal_id'])
    if (payment_body.get('schema') != 'PAYROLL_PAID_INCOME_V1'
            or payment_body.get('previous_sources') != [source]
            or payment_body.get('component_issue') is not None
            or payment_body.get('component_evidence', {}).get('body', {}).get('previous') != [advance_slices]):
        raise PaidIncomeError('Prior payment must retain the exact automatic advance and salary components')
    prior = payment_body.get('previous_allocations')
    if (not isinstance(prior, list) or len(prior) != 1 or not isinstance(prior[0], dict)
            or set(prior[0]) != set(allocation)
            or any(money(prior[0][name]) != money(value) for name, value in allocation.items())):
        raise PaidIncomeError('Prior payment differs from native automatic advance gross and taxes')


async def capture_recovery_paid_source(db,*,company_id,case,review,income,plan,data,prior_events=()):
    """Capture before insertion of this Event and any paired cash Payment."""
    calculation=await db.get(PayrollCalculation,data.income_calculation_id)
    if calculation is None or calculation.company_id!=company_id:
        raise PaidIncomeError('Current native earning source is missing')
    period=await db.get(PayrollPeriod,calculation.payroll_period_id)
    chain=await sick_settlement_chain(db,company_id=company_id,calculation_id=calculation.id)
    target=debt_earning_target(case,review,chain,collection=data.model_dump(mode='json'),
        authority=income['authority']['facts'],prior=prior_events)
    current_sources=await load_component_sources(db,company_id=company_id,calculation=calculation,period=period)
    if any(row['income_type'] not in {'salary','supplement','minimum_wage'} or row['funding']!='employer' or row['accrual_month']!=period.start_date.strftime('%Y-%m') for row in current_sources):
        raise PaidIncomeError('Dated sick/leave or mixed income requires coordinated recovery component allocation')
    prior=[];provenance=[];components=[]
    from app.services.payroll_paid_income_service import allocation_from_record,validate_live_paid_income
    active = [item for item in income['settlements'] if item['active']]
    mixed = {item['kind'] for item in active} == {'advance', 'payment'}
    if mixed and (len(active) != 2 or active[0]['kind'] != 'advance'
                  or target['same_income'] or len(chain) != 1 or income['recognition']):
        raise PaidIncomeError('Mixed prior settlement requires one advance then one payment on uncorrected income')
    for item in income['settlements']:
        if not item['active']:
            continue
        j=item['journal']
        if j is None or j['status']!='posted':
            raise PaidIncomeError('Unposted prior income reservation has no actual paid gross/tax allocation')
        if item['kind']=='payment':
            payment=await db.get(PayrollDisbursement,item['row']['id'])
            record=await db.scalar(select(PayrollPaidIncome).where(PayrollPaidIncome.company_id==company_id,
                PayrollPaidIncome.payroll_disbursement_id==payment.id))
            if record is None:
                raise PaidIncomeError('Actual immutable prior paid-income allocation required for recovery')
            body=allocation_from_record(record)
            old_calc=await db.get(PayrollCalculation,payment.payroll_calculation_id)
            old_period=await db.get(PayrollPeriod,old_calc.payroll_period_id)
            if old_calc.id not in chain or body['calculation_id']!=old_calc.id:
                raise PaidIncomeError('Prior payment does not belong to the exact financial earning lineage')
            await validate_live_paid_income(db,company_id=company_id,calculation=old_calc,period=old_period,record=record,body=body)
            if body.get('component_evidence') is None:
                raise PaidIncomeError('Prior actual payment lacks native earning component allocation')
            if mixed:
                if (old_calc.id != calculation.id or payment.withheld_amount
                        or str(active[0]['row']['payment_date']) > str(payment.payment_date)
                        or payment.payment_date > case.assessed_on or record.created_at >= case.created_at):
                    raise PaidIncomeError('Ordinary payment must follow its advance and predate debt registration')
                verify_prior_payment_after_advance(payment_body=body, previous=provenance[0],
                    allocation=prior[0]['allocation'], advance_slices=components[0])
            slices,lineage=await _remap_slices(db,company_id=company_id,calculation=calculation,old_calculation_id=old_calc.id,
                slices=body['component_evidence']['body']['slices'],current_sources=current_sources)
            key=f'payment:{payment.id}'
            prior.append(dict(source_key=key,allocation=body['allocation']))
            components.append(dict(settlement_id=key,slices=slices))
            provenance.append(dict(kind='payment',source_key=key,payment_id=payment.id,
                paid_income_record=snapshot_row(record),original_calculation_id=old_calc.id,lineage=lineage))
        elif item['kind']=='advance':
            from app.models.payroll_advance import PayrollAdvance
            from app.services.payroll_advance_tax_source_proof import (
                AdvanceTaxSourceProofError, verify_automatic_advance_tax_source_in_db,
            )
            from app.services.payroll_paid_income_components import allocate_components
            advance = await db.get(PayrollAdvance, item['row']['id'])
            if (not advance or advance.company_id != company_id
                    or advance.payroll_period_id != period.id
                    or advance.employment_contract_id != calculation.employment_contract_id
                    or advance.withheld_amount or str(advance.payment_date) != str(j['entry_date'])):
                raise PaidIncomeError('Posted advance requires the same earning and no competing deduction')
            try:
                native = await verify_automatic_advance_tax_source_in_db(db, advance)
            except AdvanceTaxSourceProofError as exc:
                raise PaidIncomeError('Prior advance requires verified automatic tax sources') from exc
            taxes = {c.component:c.amount for c in native.components}
            if set(taxes) != {'personal_income_tax','military_levy','unified_social_contribution'}:
                raise PaidIncomeError('Advance requires exact PIT, levy and employer contribution evidence')
            allocation = {k:format(money(v),'.2f') for k,v in dict(
                gross=native.gross_amount, net=native.net_amount,
                pit=taxes['personal_income_tax'], levy=taxes['military_levy']).items()}
            key = f'advance:{advance.id}'
            slices = allocate_components(sources=current_sources, previous=components,
                                         gross=allocation['gross'], salary_only=True)
            components.append(dict(settlement_id=key, slices=slices))
            prior.append(dict(source_key=key, allocation=allocation))
            provenance.append(dict(kind='advance', source_key=key, advance_id=advance.id,
                                   journal_id=j['id']))
        else:
            raise PaidIncomeError('Unexpected recovery settlement kind')
    # A previous cash-linked Event is already covered by its PaidIncome record.
    # A previous zero-cash Event still consumed real gross/tax and must be kept.
    reversed_ids={e['reverses_id'] for e in income['recovery_events'] if e['kind']=='reversal'}
    for item in income['recovery_events']:
        if item['kind']!='withholding' or item['id'] in reversed_ids or item['disbursement_id'] is not None:
            continue
        proof=item['source_snapshot'].get('paid_income')
        if proof is not None:verify_recovery_paid_math(proof,event_source=item['source_snapshot'])
        if proof is None:
            raise PaidIncomeError('Prior zero-cash collection lacks frozen native paid-income allocation')
        key=f"recovery:{item['id']}"
        slices,lineage=await _remap_slices(db,company_id=company_id,calculation=calculation,
            old_calculation_id=item['income_calculation_id'],slices=proof['component_evidence']['body']['slices'],current_sources=current_sources)
        prior.append(dict(source_key=key,allocation=proof['result']['allocation']));components.append(dict(settlement_id=key,slices=slices))
        provenance.append(dict(kind='recovery',source_key=key,event_id=item['id'],source_sha256=item['source_sha256'],lineage=lineage))
    totals={k:sum((money(t['amount']) for t in income['tax_lines'] if t['component']==component),D(0))
        for k,component in [('pit','personal_income_tax'),('levy','military_levy')]}
    reclassified=sum((money(r['allocated_principal']) for r in income['recognition']),D(0))
    monthly={key:format(money(value),'.2f') for key,value in dict(gross=income['statutory']['gross_amount'],pit=totals['pit'],levy=totals['levy'],reclassified_principal=reclassified).items()}
    result=recovery_paid_residual(**monthly,previous=prior,principal=plan.principal,penalty=plan.penalty,
        same_income=target['same_income'],cash=plan.cash_after,own_principal=target.get('own_principal'))
    evidence=component_evidence(sources=current_sources,previous=components,gross=result['allocation']['gross'])
    return canonical(dict(schema='psp-recovery-paid-source-v1',company_id=company_id,employee_id=case.employee_id,
        calculation_id=calculation.id,payroll_period_id=period.id,accrual_month=period.start_date.strftime('%Y-%m'),
        financial_lineage_ids=list(chain),debt_target=target,monthly_source=monthly,
        previous_allocations=prior,previous_sources=provenance,component_evidence=evidence,result=result))


def verify_recovery_paid_math(proof,*,event_source):
    """Hash-consistent money is insufficient; live native proof is separate."""
    try:
        if proof['schema']!='psp-recovery-paid-source-v1':raise ValueError
        payload=event_source['payload'];plan=event_source['plan']
        if 'case' in event_source:
            from types import SimpleNamespace
            target = debt_earning_target(SimpleNamespace(**event_source['case']),
                SimpleNamespace(**event_source['review']), proof['financial_lineage_ids'], collection=payload,
                authority=event_source['income']['authority']['facts'], prior=event_source['prior_events'])
            if target != proof['debt_target']:
                raise ValueError('Frozen debt does not match the reviewed corrections')
        expected=recovery_paid_residual(**proof['monthly_source'],previous=proof['previous_allocations'],
            principal=payload['principal'],penalty=payload['penalty'],same_income=proof['debt_target']['same_income'],cash=plan['cash_after'],
            own_principal=proof['debt_target'].get('own_principal'))
        from app.services.payroll_paid_income_components import verify_component_evidence
        components=verify_component_evidence(proof['component_evidence'])
        if proof['result']!=expected or money(components['gross'])!=money(expected['allocation']['gross']):raise ValueError
        return proof
    except (ValueError,TypeError,KeyError) as exc:
        raise PaidIncomeError('Corrupt recovery paid-income allocation') from exc

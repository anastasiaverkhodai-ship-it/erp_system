"""Separate internal-job salary average backed by actual reviewed peer cases.

The 31-day check is a conservative supported-range guard, not a new legal cap.
New snapshots also retain monthly source proof; neither check is legal approval.
"""
from decimal import Decimal as D
from sqlalchemy import select
from app.models.employment_contract import EmploymentContract
from app.models.leave_request import LeaveRequest
from app.models.payroll_insurance_evidence import PayrollInsuranceEvidence
from app.models.payroll_sick_leave import PayrollSickLeaveCalculation
from app.services.payroll_sick_revision_service import current_sick_calculation_filter
from app.services.payroll_sick_allocation import maximum_contribution_base
from app.services.payroll_sick_leave_service import PayrollSickLeaveDerivationError


def validate_internal_salary_snapshot(snapshot, *, basis, contract_id, case_start):
    try:
        own=D(basis['eligible_earnings'])/D(basis['eligible_days'])
        maximum=maximum_contribution_base(basis['limit_reference_end'])
        if (snapshot['scope']!='same_company_reviewed_case_averages'
            or snapshot['contract_id']!=contract_id or snapshot['case_start']!=case_start.isoformat()
            or D(snapshot['own_average'])!=own or D(snapshot['maximum'])!=maximum):
            raise ValueError()
        rows=snapshot['other_jobs'];seen=set();sources=set();other=D(0)
        if not isinstance(rows,list) or not rows:
            raise ValueError()
        for row in rows:
            if not isinstance(row,dict):
                raise ValueError()
            kind=row.get('source_kind','calculated_case')
            if kind=='calculated_case':
                keys=('contract_id','calculation_id','revision','insurance_evidence_id')
                source=('calculation',row.get('calculation_id'))
            elif kind in {'reviewed_correction_basis','first_day_minimum_wage'}:
                from app.services.idempotency_fingerprint_service import generate_request_fingerprint
                keys=('contract_id','insurance_evidence_id','leave_request_id','reviewed_by')
                if kind=='reviewed_correction_basis':keys+=('original_calculation_id',)
                else:keys+=('approved_by',)
                source=(kind,row.get('original_calculation_id') if kind=='reviewed_correction_basis' else row.get('insurance_evidence_id'))
                frozen=row['basis']
                if (row.get('effective_on')!=case_start.isoformat() or not isinstance(frozen,dict)
                    or generate_request_fingerprint(frozen)!=row['basis_sha256']
                    or D(frozen['eligible_earnings'])!=D(row['eligible_earnings'])
                    or D(frozen['eligible_days'])!=D(row['eligible_days'])
                    or not isinstance(frozen['sources'],list) or not frozen['sources']):
                    raise ValueError()
                if kind=='first_day_minimum_wage':
                    minimum_sources=[x for x in frozen['sources'] if x.get('source_type')=='replacement_minimum_wage_evidence']
                    if (frozen.get('basis_method')!='first_day_minimum_wage' or D(row['eligible_days'])!=D('30.44')
                        or len(minimum_sources)!=1 or minimum_sources[0]['source_id']!=row['insurance_evidence_id']):
                        raise ValueError()
            elif kind=='first_day_salary_rate':
                keys=('contract_id','salary_rate_id','leave_request_id','approved_by')
                source=('salary_rate',row.get('salary_rate_id'))
                if row.get('effective_on')!=case_start.isoformat() or D(row['eligible_days'])!=D('30.44') or D(row['eligible_earnings'])<=0:
                    raise ValueError()
            else:
                raise ValueError()
            for key in keys:
                if type(row[key]) is not int or row[key]<=0:
                    raise ValueError()
            if row['contract_id']==contract_id or row['contract_id'] in seen or source in sources:
                raise ValueError()
            if any(isinstance(row[k],bool) for k in ('eligible_earnings','eligible_days')):
                raise ValueError()
            average=D(row['eligible_earnings'])/D(row['eligible_days'])
            if not average.is_finite() or average<0 or D(row['eligible_days'])<=0:
                raise ValueError()
            seen.add(row['contract_id']);sources.add(source);other+=average
        from app.services.payroll_sick_limit_review import payment_bound
        bound = payment_bound(basis, (D(r['eligible_earnings']) / D(r['eligible_days']) for r in rows))
        if (D(snapshot['combined_average']) != own + other
                or (bound is not None and ('monthly_source_proof' not in snapshot
                    or snapshot.get('payment_bound') != bound))
                or (bound is None and 'payment_bound' in snapshot)):
            raise ValueError()
        if 'monthly_source_proof' in snapshot or any('monthly_source_basis' in row for row in rows):
            from app.services.payroll_sick_replacement_limits import monthly_replacement_proof
            expected=monthly_replacement_proof(own_basis=basis,contract_id=contract_id,other_jobs=rows)
            if snapshot.get('monthly_source_proof')!=expected:
                raise ValueError()
    except (KeyError,TypeError,ValueError,ArithmeticError):
        raise PayrollSickLeaveDerivationError('Invalid or unsupported internal salary-average evidence')
    return snapshot


async def internal_salary_basis(db, *, company_id, contract, basis, case_start, benefit_case, rule_code, correction_source_ids=(), correction_evidence_ids=None, own_evidence_id=None):
    peers=list((await db.scalars(select(EmploymentContract).where(
        EmploymentContract.company_id==company_id,EmploymentContract.employee_id==contract.employee_id,
        EmploymentContract.id!=contract.id,EmploymentContract.status!='cancelled',
        EmploymentContract.start_date<=case_start,
        EmploymentContract.end_date.is_(None)|(EmploymentContract.end_date>=case_start)))).all())
    if not peers or sum(p.employment_kind=='primary' for p in peers)!=1 or any(p.employment_kind not in {'primary','internal_secondary'} for p in peers):
        raise PayrollSickLeaveDerivationError('Internal salary replacement requires complete primary employment')
    peer_ids={p.id for p in peers}
    records=(await db.execute(select(PayrollSickLeaveCalculation,PayrollInsuranceEvidence,LeaveRequest)
        .join(PayrollInsuranceEvidence,(PayrollInsuranceEvidence.company_id==PayrollSickLeaveCalculation.company_id)&
            (PayrollInsuranceEvidence.id==PayrollSickLeaveCalculation.insurance_evidence_id))
        .join(LeaveRequest,(LeaveRequest.company_id==PayrollSickLeaveCalculation.company_id)&
            (LeaveRequest.id==PayrollSickLeaveCalculation.leave_request_id))
        .where(PayrollSickLeaveCalculation.company_id==company_id,
            PayrollSickLeaveCalculation.employment_contract_id.in_(peer_ids),current_sick_calculation_filter(),
            PayrollInsuranceEvidence.employee_id==contract.employee_id,PayrollInsuranceEvidence.case_start==case_start,
            PayrollInsuranceEvidence.status=='verified',LeaveRequest.status=='approved',LeaveRequest.start_date==case_start)
        .order_by(PayrollSickLeaveCalculation.employment_contract_id))).all()
    # A coordinated replacement may rederive a first-day peer from its
    # actual salary rate and approved certificate. Historical calculations
    # remain unchanged; their stale rates must not enter the new snapshot.
    first_day_ids={p.id for p in peers if p.start_date==case_start}
    replaced_first_day_ids={c.id for c,_,_ in records
        if correction_evidence_ids is None and c.id in correction_source_ids and c.employment_contract_id in first_day_ids}
    records=[row for row in records if row[0].id not in replaced_first_day_ids]
    found={c.employment_contract_id for c,_,_ in records}
    if len(found)!=len(records) or not found.issubset(peer_ids):
        raise PayrollSickLeaveDerivationError('Ambiguous internal initial-case calculation')
    rows=[]
    for calc,evidence,leave in records:
        if calc.rule_code!=rule_code or calc.benefit_case_code!=benefit_case or not calc.insurance_assessment:
            raise PayrollSickLeaveDerivationError('Other internal job has incompatible insurance-case evidence')
        if calc.eligible_days<=0 or calc.eligible_earnings<0:
            raise PayrollSickLeaveDerivationError('Other internal job has invalid average basis')
        if correction_evidence_ids is not None and calc.id in correction_source_ids:
            from app.services.payroll_sick_initial_basis import initial_sick_basis
            from app.services.payroll_insurance_evidence_service import get_insurance_evidence
            from app.services.payroll_sick_allocation import effective_sick_leave
            from app.services.idempotency_fingerprint_service import generate_request_fingerprint
            import json
            identifier=correction_evidence_ids.get(calc.id)
            if type(identifier) is not int or identifier<=0:
                raise PayrollSickLeaveDerivationError('Coordinated peer requires its reviewed evidence')
            proof=await get_insurance_evidence(db,company_id=company_id,evidence_id=identifier,lock=True)
            if proof.status!='verified' or proof.employee_id!=contract.employee_id or proof.case_start!=case_start:
                raise PayrollSickLeaveDerivationError('Coordinated peer proof does not match the insurance case')
            peer=next(p for p in peers if p.id==calc.employment_contract_id)
            rebuilt=await initial_sick_basis(db,company_id=company_id,contract=peer,
                leave=effective_sick_leave(calc,leave),evidence=proof)
            if rebuilt.get('basis_method') not in {'first_day_monthly_salary','documented_no_earnings_monthly_salary','first_day_minimum_wage','documented_no_earnings_minimum_wage'}:
                from app.services.payroll_sick_initial_basis import cap_sick_reference_basis
                cap_sick_reference_basis(rebuilt)
            frozen=json.loads(json.dumps(rebuilt,default=str))
            rows.append(dict(source_kind='reviewed_correction_basis',contract_id=peer.id,
                original_calculation_id=calc.id,insurance_evidence_id=proof.id,
                leave_request_id=leave.id,reviewed_by=proof.reviewed_by,
                effective_on=case_start.isoformat(),basis=frozen,basis_sha256=generate_request_fingerprint(frozen),
                monthly_source_basis=rebuilt,
                eligible_earnings=str(rebuilt['eligible_earnings']),eligible_days=str(rebuilt['eligible_days'])))
            continue
        linked=(calc.insurance_assessment.get('internal_salary_basis') or {}).get('other_jobs',[])
        references=[x for x in linked if x.get('contract_id')==contract.id and x.get('source_kind') in {'first_day_salary_rate','first_day_minimum_wage'}]
        if len(references)>1:
            raise PayrollSickLeaveDerivationError('Ambiguous frozen first-day peer basis')
        if references and (D(references[0]['eligible_earnings'])!=D(basis['eligible_earnings']) or D(references[0]['eligible_days'])!=D(basis['eligible_days'])):
            raise PayrollSickLeaveDerivationError('Salary changed after a dependent internal calculation; coordinated correction required')
        if references and references[0].get('source_kind')=='first_day_minimum_wage' and references[0]['insurance_evidence_id']!=own_evidence_id:
            raise PayrollSickLeaveDerivationError('Minimum salary proof changed after a dependent calculation; coordinated correction required')
        from app.services.payroll_sick_leave_service import list_sick_leave_calculation_sources
        saved_sources=await list_sick_leave_calculation_sources(db,company_id=company_id,sick_leave_calculation_id=calc.id)
        monthly_basis=dict(reference_period_start=calc.reference_period_start,reference_period_end=calc.reference_period_end,
            limit_reference_end=calc.reference_period_end or calc.insurance_assessment.get('limit_reference_end'),
            basis_method=calc.insurance_assessment.get('basis_method','actual_history'),
            eligible_earnings=calc.eligible_earnings,eligible_days=calc.eligible_days,
            sources=[dict(source_type=s.source_type,source_id=s.source_id,source_period_start=s.source_period_start,
                source_period_end=s.source_period_end,earnings_amount=s.earnings_amount,eligible_days=s.eligible_days)
                for s in saved_sources if s.source_type!='insurance_service_evidence'])
        rows.append(dict(contract_id=calc.employment_contract_id,calculation_id=calc.id,revision=calc.revision,
            insurance_evidence_id=evidence.id,eligible_earnings=str(calc.eligible_earnings),eligible_days=str(calc.eligible_days),
            monthly_source_basis=monthly_basis))
    # First-day contracts can have their own approved certificate and real
    # salary basis before another payable calculation is created. This avoids
    # a circular requirement between simultaneous new internal jobs.
    for peer in sorted(peers,key=lambda p:p.id):
        if peer.id in found:
            continue
        certificates=list((await db.scalars(select(LeaveRequest).where(
            LeaveRequest.company_id==company_id,LeaveRequest.employment_contract_id==peer.id,
            LeaveRequest.leave_type=='sick',LeaveRequest.status=='approved',
            LeaveRequest.start_date==case_start))).all())
        if peer.start_date!=case_start or len(certificates)!=1:
            raise PayrollSickLeaveDerivationError('Each other internal job requires its calculated reviewed initial case or documented first-day basis')
        certificate=certificates[0]
        if not certificate.approved_by or not certificate.approved_at:
            raise PayrollSickLeaveDerivationError('Other first-day job requires an approved certificate')
        existing=await db.scalar(select(PayrollSickLeaveCalculation.id).where(
            PayrollSickLeaveCalculation.company_id==company_id,
            PayrollSickLeaveCalculation.leave_request_id==certificate.id,current_sick_calculation_filter(),
            PayrollSickLeaveCalculation.id.not_in(replaced_first_day_ids)))
        if existing is not None:
            raise PayrollSickLeaveDerivationError('An unverified existing peer calculation cannot be replaced by salary evidence')
        from app.services.payroll_sick_first_day_service import first_day_salary_basis
        candidates=list((await db.scalars(select(PayrollInsuranceEvidence).where(
            PayrollInsuranceEvidence.company_id==company_id,PayrollInsuranceEvidence.employee_id==contract.employee_id,
            PayrollInsuranceEvidence.case_start==case_start,PayrollInsuranceEvidence.status=='verified',
            PayrollInsuranceEvidence.minimum_salary.is_not(None)))).all())
        candidates=[proof for proof in candidates if proof.minimum_salary.get('employment_contract_id')==peer.id]
        if len(candidates)>1:
            raise PayrollSickLeaveDerivationError('Ambiguous reviewed minimum salary proof for first-day peer')
        minimum_proof=candidates[0] if candidates else None
        peer_basis=await first_day_salary_basis(db,company_id=company_id,contract=peer,case_start=case_start,limited=False,
            _minimum_wage_evidence=minimum_proof)
        if minimum_proof is not None:
            from app.services.idempotency_fingerprint_service import generate_request_fingerprint
            import json
            frozen=json.loads(json.dumps(peer_basis,default=str))
            rows.append(dict(source_kind='first_day_minimum_wage',contract_id=peer.id,
                insurance_evidence_id=minimum_proof.id,reviewed_by=minimum_proof.reviewed_by,
                leave_request_id=certificate.id,approved_by=certificate.approved_by,effective_on=case_start.isoformat(),
                basis=frozen,basis_sha256=generate_request_fingerprint(frozen),monthly_source_basis=peer_basis,
                eligible_earnings=str(peer_basis['eligible_earnings']),eligible_days=str(peer_basis['eligible_days'])))
            continue
        rates=[x for x in peer_basis['sources'] if x['source_type']=='replacement_salary_rate']
        if len(rates)!=1:
            raise PayrollSickLeaveDerivationError('Other first-day job requires one documented salary rate')
        rows.append(dict(source_kind='first_day_salary_rate',contract_id=peer.id,salary_rate_id=rates[0]['source_id'],
            leave_request_id=certificate.id,approved_by=certificate.approved_by,effective_on=case_start.isoformat(),
            monthly_source_basis=peer_basis,
            eligible_earnings=str(peer_basis['eligible_earnings']),eligible_days=str(peer_basis['eligible_days'])))
    from app.services.payroll_sick_replacement_limits import frozen_basis,monthly_replacement_proof
    for row in rows:
        row['monthly_source_basis']=frozen_basis(row['monthly_source_basis'])
    rows.sort(key=lambda row:row['contract_id'])
    own=D(basis['eligible_earnings'])/D(basis['eligible_days'])
    snapshot=dict(scope='same_company_reviewed_case_averages',contract_id=contract.id,case_start=case_start.isoformat(),
        own_average=str(own),combined_average=str(own+sum((D(x['eligible_earnings'])/D(x['eligible_days']) for x in rows),D(0))),
        maximum=str(maximum_contribution_base(basis['limit_reference_end'])),other_jobs=rows,
        monthly_source_proof=monthly_replacement_proof(own_basis=basis,contract_id=contract.id,other_jobs=rows))
    from app.services.payroll_sick_limit_review import payment_bound
    bound = payment_bound(basis, (D(r['eligible_earnings']) / D(r['eligible_days']) for r in rows))
    if bound:
        snapshot['payment_bound'] = bound
    return validate_internal_salary_snapshot(snapshot,basis=basis,contract_id=contract.id,case_start=case_start)

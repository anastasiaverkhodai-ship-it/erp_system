"""Recognize old PIT debt within a reviewed same-month employment expansion.

Only old financial revisions take part in the receivable. New wages have
their own payroll and their own taxes. The collection event is separate.
"""
from decimal import Decimal as D

from sqlalchemy import select

from app.models.company import Company
from app.models.payroll import PayrollCalculation
from app.models.payroll_employment_expansion import (
    PayrollEmploymentExpansionRequest as Request, PayrollEmploymentExpansionReview as Review,
)
from app.models.payroll_sick_correction_application import (
    PayrollSickCorrectionApplication as Application, PayrollSickPayrollRevision as Revision,
)
from app.schemas.payroll_employment_expansion import (
    EmploymentExpansionCreate, EmploymentRecoveryCaseCreate,
)
from app.schemas.payroll_psp_recovery import RecoveryReviewCreate
from app.services.payroll_psp_recovery_plan import (
    RecoveryError, RecoveryKind, TaxCorrectionFact, assess_debt,
)
from app.services.payroll_psp_recovery_source import document_covers, verified_evidence
from app.services.payroll_revision_service import require_current_calculation
from app.services.payroll_sick_correction_application_service import snapshot_json
from app.services.payroll_sick_financial_sources import load_financial_snapshot, recognized_sick_chain
from app.services.payroll_tax_policy_correction_source import canonical, snapshot_row, source_hash


def _evidence_reference(row):
    return dict(id=row.id, fingerprint=row.fingerprint, source_sha256=row.source_sha256)


async def capture_basis(db, *, company_id, employee_id, source, request):
    """Authenticate the old employer-month statement separately from new pay."""
    company = await db.get(Company, company_id)
    if company is None or not company.edrpou:
        raise RecoveryError('Native employer identity required for actual withholding')
    context = source['psp_claim_context']
    if (context.get('restoration') is None and any(
            event['kind'] == 'verified_169_2_4_violation' for event in context.get('lifecycle_events', []))):
        raise RecoveryError('Known active violation requires the corresponding penalty-bearing case')
    employer = 'UA:' + company.edrpou
    basis = request.recovery_basis
    actual, facts, document = await verified_evidence(
        db, company_id=company_id, employee_id=employee_id,
        evidence_id=basis.actual_withholding_evidence_ids[0], kind='actual_withholding')
    original_pit = sum((D(item['financial']['personal_income_tax']) for item in source['old_sources']), D(0))
    if (facts.payroll_period_id != source['payroll_period_id']
            or sorted(facts.original_calculation_ids) != source['old_calculation_ids']
            or facts.issuer_employer_key != employer or facts.actual_pit_withheld != original_pit
            or facts.withholding_date > request.correction_date or document.received_on > request.correction_date
            or any(not ref.strip() for ref in facts.source_transaction_references)):
        raise RecoveryError('Actual withholding must match the complete old payroll, employer and date')
    authority, rights, document = await verified_evidence(
        db, company_id=company_id, employee_id=employee_id,
        evidence_id=basis.authority_evidence_id, kind='collection_authority')
    if (rights.applicable_from > request.correction_date or not document_covers(document, request.correction_date)
            or rights.applicable_to is not None and rights.applicable_to < request.correction_date):
        raise RecoveryError('Collection authority must be received and applicable at assessment')
    return dict(schema='employment-recovery-basis-v1', employer_key=employer,
                actual_withholding=_evidence_reference(actual), authority=_evidence_reference(authority))


def case_command(request):
    submitted = EmploymentExpansionCreate.model_validate(request.payload)
    if submitted.recovery_basis is None:
        raise RecoveryError('Employment request lacks actual recovery evidence')
    return EmploymentRecoveryCaseCreate(
        employee_id=request.employee_id, employment_expansion_request_id=request.id,
        assessed_on=submitted.correction_date, reason=submitted.reason,
        request_key=f'employment-recovery:{request.id}', **submitted.recovery_basis.model_dump())


def assess_old_revisions(request, review, application, revisions):
    """A signed employer USC movement is reconciled by its own accrual."""
    originals = request.source_snapshot['old_calculation_ids']
    replacements = [dict(original_calculation_id=r.original_calculation_id,
                         replacement_calculation_id=r.replacement_calculation_id) for r in revisions]
    fresh = [x['payroll_calculation_id'] for x in review.output_members['fresh']]
    outputs = [r.replacement_calculation_id for r in revisions] + fresh
    if (not originals or not fresh or originals != sorted(set(originals))
            or [r.original_calculation_id for r in revisions] != originals
            or review.output_members['replacements'] != replacements
            or len(outputs) != len(set(outputs)) or set(outputs).intersection(originals)
            or sorted(outputs) != sorted(application.payroll_calculation_ids)
            or sorted(outputs) != review.output_members['calculation_ids']):
        raise RecoveryError('Exact old revisions and disjoint fresh payroll membership required')
    corrections = []
    for row in revisions:
        if row.company_id != request.company_id or row.application_id != application.id:
            raise RecoveryError('Revision belongs to another payroll application')
        before, after = row.original_financial, row.replacement_financial
        unchanged = all(D(before[k]) == D(after[k])
                        for k in ('employer_gross', 'insurer_gross', 'military_levy'))
        corrections.append(TaxCorrectionFact(
            row.id, request.payroll_period_id, request.company_id, request.employee_id,
            application.correction_date, D(before['personal_income_tax']), D(after['personal_income_tax']),
            D(before['net']), D(after['net']), D(before['gross']), D(after['gross']),
            unchanged, request.id, review.id, request.source_sha256))
    return assess_debt(company_id=request.company_id, employee_id=request.employee_id,
                       kind=RecoveryKind.RECALCULATION, expected_revision_ids=[r.id for r in revisions],
                       corrections=corrections, assessed_on=application.correction_date)


async def capture_case_source(db, *, company_id, data):
    request = await db.scalar(select(Request).where(
        Request.company_id == company_id, Request.id == data.employment_expansion_request_id
    ).execution_options(populate_existing=True))
    if (request is None or request.employee_id != data.employee_id
            or source_hash(request.payload) != request.fingerprint
            or source_hash(request.source_snapshot) != request.source_sha256
            or request.source_snapshot.get('schema') != 'payroll-employment-expansion-source-v2'
            or data != case_command(request)):
        raise RecoveryError('Exact command authorized by the immutable employment request required')
    review = await db.scalar(select(Review).where(
        Review.company_id == company_id, Review.request_id == request.id))
    application = await db.get(Application, review.application_id) if review else None
    if (review is None or application is None or application.company_id != company_id
            or application.source_kind != 'employment' or application.created_by != request.created_by
            or application.request_fingerprint != request.fingerprint or review.reviewed_by == request.created_by
            or review.reviewed_fingerprint != request.fingerprint
            or review.reviewed_source_sha256 != request.source_sha256
            or application.correction_date != data.assessed_on):
        raise RecoveryError('Actual independent complete employment application required for recovery')
    revisions = list((await db.scalars(select(Revision).where(
        Revision.company_id == company_id, Revision.application_id == application.id
    ).order_by(Revision.original_calculation_id))).all())
    debt = assess_old_revisions(request, review, application, revisions)
    basis = await capture_basis(db, company_id=company_id, employee_id=data.employee_id,
        source=request.source_snapshot, request=EmploymentExpansionCreate.model_validate(request.payload))
    if basis != request.source_snapshot['recovery_basis']:
        raise RecoveryError('Reviewed employment documentary source changed')
    for row in revisions:
        before = await load_financial_snapshot(db, company_id=company_id, calculation_id=row.original_calculation_id)
        after = await load_financial_snapshot(db, company_id=company_id, calculation_id=row.replacement_calculation_id)
        if snapshot_json(before) != row.original_financial or snapshot_json(after) != row.replacement_financial:
            raise RecoveryError('Actual employment payroll differs from the retained financial revision')
        calc = await db.get(PayrollCalculation, row.replacement_calculation_id)
        if calc is None or calc.company_id != company_id or calc.payroll_period_id != request.payroll_period_id:
            raise RecoveryError('Unrelated employment payroll output')
        await require_current_calculation(db, calculation=calc, error_type=RecoveryError)
        await recognized_sick_chain(db, company_id=company_id, calculation_id=calc.id,
                                    as_of=data.assessed_on, error_type=RecoveryError)
    # Pin the complete source and review identity without copying other employees'
    # documents or embedding all calendar snapshots again in every collection.
    member = dict(
        request=dict(id=request.id, payroll_period_id=request.payroll_period_id,
                     fingerprint=request.fingerprint, source_sha256=request.source_sha256),
        review=dict(id=review.id, reviewed_by=review.reviewed_by, application_id=application.id,
                    output_members=review.output_members),
        revisions=[snapshot_row(row) for row in revisions])
    source = canonical(dict(
        schema='psp-recovery-case-source-v2', source_kind='employment_expansion',
        company_id=company_id, employee_id=data.employee_id, employer_key=basis['employer_key'],
        members=[member], recovery_basis=basis, claim_context=None, violation_ids=[],
        principal=debt.principal, penalty=debt.penalty, assessed_on=debt.assessed_on))
    _, rights, _ = await verified_evidence(db, company_id=company_id, employee_id=data.employee_id,
        evidence_id=data.authority_evidence_id, kind='collection_authority')
    return debt, source, rights


async def recognize_debt(db, *, company_id, request, actor_id):
    from app.services.payroll_psp_recovery_service import request_recovery_case, review_recovery_case
    review = await db.scalar(select(Review).where(
        Review.company_id == company_id, Review.request_id == request.id))
    if (request.company_id != company_id or review is None
            or review.reviewed_by != actor_id or request.created_by == actor_id):
        raise RecoveryError('An independent employment reviewer must approve this exact recovery')
    # The request creator supplied both authenticated references. The applying
    # reviewer, recorded separately, must post the actual receivable journal.
    case = await request_recovery_case(db, company_id=company_id, data=case_command(request),
                                       actor_id=request.created_by)
    return await review_recovery_case(db, company_id=company_id, case_id=case.id,
        data=RecoveryReviewCreate(review_reference=f'Employment review {review.id} of request {request.id}'),
        actor_id=actor_id)


async def employment_batches(db, *, company_id, employee_id, as_of):
    rows = (await db.execute(select(Request.id, Revision).select_from(Request).join(Review,
        (Review.company_id == Request.company_id) & (Review.request_id == Request.id)).join(Application,
        (Application.company_id == Review.company_id) & (Application.id == Review.application_id)).join(Revision,
        (Revision.company_id == Application.company_id) & (Revision.application_id == Application.id)).where(
        Request.company_id == company_id, Request.employee_id == employee_id,
        Application.source_kind == 'employment', Application.correction_date <= as_of))).all()
    batches = {}
    for request_id, row in rows:
        batch = batches.setdefault(('employment', request_id), {'ids': set(), 'principal': D(0)})
        batch['ids'].add(row.id)
        batch['principal'] += D(row.replacement_financial['personal_income_tax']) - D(row.original_financial['personal_income_tax'])
    return batches

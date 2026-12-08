"""Reviewed minimum-guarantee context changes for a complete native PSP month.

Reuse sealed payroll replay, native PSP decisions, signed financial revisions
and actual settlement carry-forward. No original source, tax or payment changes.
The ordinary single-calculation correction API keeps its existing contract.
"""
from types import SimpleNamespace
from decimal import Decimal as D
from sqlalchemy import select
from app.models.payroll import PayrollCalculationLine
from app.models.payroll_minimum_wage_correction import PayrollMinimumWageCorrectionRequest as Request, PayrollMinimumWageCorrectionReview as Review
from app.models.payroll_sick_correction_application import PayrollSickCorrectionApplication as Application, PayrollSickPayrollRevision as Revision
from app.schemas.payroll_minimum_wage_correction import MinimumWageMonthCorrectionCreate
from app.services.payroll_correction_basis import verify_basis, replay_basis
from app.services.payroll_correction_recalculation_contract import verify_minimum_wage_correction_request
from app.services.payroll_mutation_guard import serialized_payroll_mutation
from app.services.payroll_tax_policy_correction_source import canonical, source_hash, capture_tax_policy_correction_source, snapshot_row


class MinimumWageMonthCorrectionError(ValueError):
    pass


async def _replacement_plan(db, *, company_id, calculation, context):
    lines = list((await db.scalars(select(PayrollCalculationLine).where(
        PayrollCalculationLine.company_id == company_id,
        PayrollCalculationLine.payroll_calculation_id == calculation.id)
        .order_by(PayrollCalculationLine.line_no, PayrollCalculationLine.id))).all())
    severance = [line for line in lines if line.line_type == 'severance']
    earnings = [line for line in lines if line.line_type != 'severance']
    working = calculation
    if severance:
        working = SimpleNamespace(**{name: getattr(calculation, name) for name in (
            'company_id', 'payroll_period_id', 'payroll_input_id', 'employment_contract_id',
            'currency_code', 'minimum_wage_assessment')},
            gross_amount=calculation.gross_amount - sum((line.amount for line in severance), D(0)))
    basis = verify_basis(working, earnings)
    gross, derived, assessment = replay_basis(basis, context)
    basis.pop('seal', None)
    basis['parent_source_fingerprint'] = basis['sha256']
    assessment['correction_basis'] = basis
    excluded = {'id', 'company_id', 'payroll_calculation_id', 'created_at'}
    columns = [column.name for column in PayrollCalculationLine.__table__.columns if column.name not in excluded]
    for line in severance:
        values = {name: getattr(line, name) for name in columns}
        values['line_no'] = len(derived) + 1
        derived.append(values)
        gross += line.amount
    return canonical(dict(original_calculation_id=calculation.id,
        minimum_wage_context=context, gross_amount=gross,
        lines=[{name: line.get(name) for name in columns} for line in derived],
        minimum_wage_assessment=assessment))


async def _capture(db, *, company_id, data):
    # The existing proof collector authenticates all native payroll/tax sources,
    # current employee-month membership, policies, PSP and actual settlements.
    original, period, calculations, source = await capture_tax_policy_correction_source(
        db, company_id=company_id, data=data)
    if period.status != 'finalized':
        raise MinimumWageMonthCorrectionError('Payroll period must be finalized')
    if any(item['psp_binding'] is None for item in source['calculations']):
        raise MinimumWageMonthCorrectionError('Coordinated minimum-wage correction requires native monthly PSP bindings')
    verified = verify_minimum_wage_correction_request(company_id=company_id,
        original_calculation_id=original.id, request_key=data.request_key, reason=data.reason,
        existing_minimum_wage_assessment=original.minimum_wage_assessment,
        corrected_minimum_wage_context=data.corrected_minimum_wage_context.model_dump(exclude_none=True))
    from app.services.payroll_sick_financial_sources import recognized_sick_chain
    # A previous zero financial delta has no own journal, but still carries a
    # recognized predecessor chain. It must not be posted as a full new accrual.
    for item in source['calculations']:
        if len(item['settlement_chain']) > 1:
            recognition = await recognized_sick_chain(db, company_id=company_id,
                calculation_id=item['id'], as_of=data.correction_date, error_type=MinimumWageMonthCorrectionError)
            item['recognition_journals'] = [snapshot_row(row) for row in recognition]
            item['accounting_mode'] = 'signed_delta'
    source['schema'] = 'payroll-minimum-wage-month-source-v1'
    source['replacement_plan'] = [await _replacement_plan(db, company_id=company_id, calculation=calc,
        context=verified.minimum_wage_context if calc.id == original.id else calc.minimum_wage_assessment.get('request'))
        for calc in calculations]
    return original, period, calculations, canonical(source)


@serialized_payroll_mutation(MinimumWageMonthCorrectionError)
async def request_minimum_wage_month_correction(db, *, company_id, data, actor_id):
    data = MinimumWageMonthCorrectionCreate.model_validate(data)
    payload = data.model_dump(mode='json')
    fingerprint = source_hash(payload)
    existing = await db.scalar(select(Request).where(Request.company_id == company_id,
        Request.request_key == data.request_key))
    if existing is not None:
        if existing.fingerprint != fingerprint or existing.payload != payload or existing.created_by != actor_id:
            raise MinimumWageMonthCorrectionError('Request key contains different minimum-wage correction')
        return existing
    _, period, _, source = await _capture(db, company_id=company_id, data=data)
    row = Request(company_id=company_id, employee_id=source['employee_id'], payroll_period_id=period.id,
        calculation_id=data.calculation_id, request_key=data.request_key, payload=payload,
        fingerprint=fingerprint, source_snapshot=source, source_sha256=source_hash(source), created_by=actor_id)
    db.add(row)
    await db.flush()
    return row


async def _assert_replacement(db, *, company_id, replacement, expected):
    if canonical(replacement.gross_amount) != expected['gross_amount']:
        raise MinimumWageMonthCorrectionError('Replacement gross differs from independently reviewed replay')
    assessment = dict(replacement.minimum_wage_assessment)
    basis = dict(assessment['correction_basis'])
    basis.pop('seal', None)  # Only the database may add its creation-time seal.
    assessment['correction_basis'] = basis
    if canonical(assessment) != expected['minimum_wage_assessment']:
        raise MinimumWageMonthCorrectionError('Replacement guarantee context differs from reviewed replay')
    lines = list((await db.scalars(select(PayrollCalculationLine).where(
        PayrollCalculationLine.company_id == company_id,
        PayrollCalculationLine.payroll_calculation_id == replacement.id)
        .order_by(PayrollCalculationLine.line_no, PayrollCalculationLine.id))).all())
    excluded = {'id', 'company_id', 'payroll_calculation_id', 'created_at'}
    actual = [canonical({column.name: getattr(line, column.name)
        for column in PayrollCalculationLine.__table__.columns if column.name not in excluded}) for line in lines]
    if actual != expected['lines']:
        raise MinimumWageMonthCorrectionError('Replacement earnings differ from reviewed sealed-source replay')


@serialized_payroll_mutation(MinimumWageMonthCorrectionError)
async def apply_minimum_wage_month_correction(db, *, company_id, request_id, actor_id):
    request = await db.scalar(select(Request).where(Request.company_id == company_id,
        Request.id == request_id).execution_options(populate_existing=True))
    if request is None:
        raise MinimumWageMonthCorrectionError('Minimum-wage month correction request not found')
    if actor_id == request.created_by:
        raise MinimumWageMonthCorrectionError('Independent reviewer required for minimum-wage correction')
    review = await db.scalar(select(Review).where(Review.company_id == company_id, Review.request_id == request.id))
    if review is not None:
        if review.reviewed_by != actor_id:
            raise MinimumWageMonthCorrectionError('Correction was already applied by another reviewer')
        return await db.get(Application, review.application_id)
    data = MinimumWageMonthCorrectionCreate.model_validate(request.payload)
    if source_hash(request.payload) != request.fingerprint or source_hash(request.source_snapshot) != request.source_sha256:
        raise MinimumWageMonthCorrectionError('Minimum-wage request fingerprint mismatch')
    anchor, period, originals, source = await _capture(db, company_id=company_id, data=data)
    if (source != request.source_snapshot or source_hash(source) != request.source_sha256
            or request.employee_id != source['employee_id'] or request.payroll_period_id != period.id
            or request.calculation_id != anchor.id):
        raise MinimumWageMonthCorrectionError('Employee-month sources changed since independent review request')
    from app.services.accounting_period_service import ensure_period_open
    await ensure_period_open(company_id, data.correction_date, db)
    from app.services.payroll_sick_financial_sources import load_financial_snapshot
    from app.services.payroll_sick_payroll_revision_service import build_sick_payroll_revision
    from app.services.payroll_sick_correction_application_service import snapshot_json
    from app.services.payroll_statutory_service import calculate_payroll_statutory_result
    from app.services.payroll_sick_correction_journal import build_sick_difference_journal
    from app.services.payroll_accounting_service import generate_and_post_payroll_journal_entry
    from app.services.accounting_posting import post_journal_entry
    async with db.begin_nested():
        before = {calc.id: await load_financial_snapshot(db, company_id=company_id,
            calculation_id=calc.id) for calc in originals}
        modes = {item['id']: item['accounting_mode'] for item in source['calculations']}
        expected = {item['original_calculation_id']: item for item in source['replacement_plan']}
        replacements = []
        for original in originals:
            new = await build_sick_payroll_revision(db, company_id=company_id, original=original,
                original_sick=None, replacement_sick=None, source_pairs=[],
                minimum_wage_context=expected[original.id]['minimum_wage_context'],
                request_key=f'min-wage:{request.id}:{original.id}', reason=data.reason, actor_id=actor_id)
            await _assert_replacement(db, company_id=company_id, replacement=new, expected=expected[original.id])
            replacements.append((original, new))
        application = Application(company_id=company_id, source_kind='min_wage',
            original_sick_id=None, replacement_sick_id=None, source_replacements={},
            payroll_calculation_ids=[new.id for _, new in replacements], request_key=f'min-wage:{request.id}',
            request_fingerprint=request.fingerprint, reason=data.reason, correction_date=data.correction_date,
            created_by=request.created_by)
        db.add(application)
        await db.flush()
        db.add(Review(company_id=company_id, request_id=request.id, application_id=application.id,
            reviewed_by=actor_id, reviewed_fingerprint=request.fingerprint,
            reviewed_source_sha256=request.source_sha256))
        await db.flush()
        # Every peer is now a new current calculation: one new immutable PSP
        # decision can be created, even when a peer's rounded tax is unchanged.
        for original, new in replacements:
            await calculate_payroll_statutory_result(db, company_id=company_id,
                payroll_calculation_id=new.id, actor_user_id=actor_id)
            after = await load_financial_snapshot(db, company_id=company_id, calculation_id=new.id)
            if modes[original.id] == 'signed_delta':
                journal = await build_sick_difference_journal(db, company_id=company_id,
                    replacement_calculation_id=new.id, original=before[original.id], replacement=after,
                    correction_date=data.correction_date, actor_id=actor_id, source_kind='min_wage')
                db.add(Revision(company_id=company_id, application_id=application.id,
                    original_calculation_id=original.id, replacement_calculation_id=new.id,
                    journal_entry_id=journal.id if journal else None,
                    original_financial=snapshot_json(before[original.id]), replacement_financial=snapshot_json(after),
                    net_delta=after.net - before[original.id].net))
                await db.flush()
                if journal is not None:
                    await post_journal_entry(db, company_id, journal.id)
            else:
                await generate_and_post_payroll_journal_entry(db, company_id=company_id,
                    payroll_calculation_id=new.id, created_by=actor_id, posting_date=data.correction_date)
        return application


async def reviewed_minimum_wage_claim_selection(db, *, company_id, calculations, claim_context):
    """Authenticate a B review before selecting PSP under an inherited tax scope.

    Return None for unrelated payroll. Callers must retain their normal scope
    checks; this permits only the complete exact B application and reviewed PSP
    context, never a global exemption for an inherited tax-policy binding.
    """
    from sqlalchemy import cast
    from sqlalchemy.dialects.postgresql import JSONB
    identifiers = {calc.id for calc in calculations}
    if not identifiers:
        return None
    rows = (await db.execute(select(Application, Review, Request).join(Review,
        (Review.company_id == Application.company_id) & (Review.application_id == Application.id))
        .join(Request, (Request.company_id == Review.company_id) & (Request.id == Review.request_id))
        .where(Application.company_id == company_id, Application.source_kind == 'min_wage',
            cast(Application.payroll_calculation_ids, JSONB).contains([min(identifiers)])))).all()
    if not rows:
        return None
    if len(rows) != 1:
        raise MinimumWageMonthCorrectionError('Ambiguous minimum-wage PSP review application')
    application, review, request = rows[0]
    if (set(application.payroll_calculation_ids) != identifiers
            or review.reviewed_by == request.created_by
            or request.fingerprint != review.reviewed_fingerprint
            or request.source_sha256 != review.reviewed_source_sha256
            or application.request_fingerprint != request.fingerprint
            or source_hash(request.payload) != request.fingerprint
            or source_hash(request.source_snapshot) != request.source_sha256
            or request.source_snapshot.get('psp_claim_context') != canonical(claim_context)
            or any(calc.company_id != company_id or calc.payroll_period_id != request.payroll_period_id
                   for calc in calculations)):
        raise MinimumWageMonthCorrectionError('Minimum-wage PSP context differs from independently reviewed source')
    return dict(mode='reviewed_min_wage', minimum_wage_request_id=request.id,
                minimum_wage_review_id=review.id, reviewed_source_sha256=request.source_sha256)

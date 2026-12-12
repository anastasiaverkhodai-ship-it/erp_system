"""Native PSP document/claim review services; caller owns transaction.

No financial assessment/collection or monthly payroll mutation is performed.
"""
from datetime import date
from calendar import monthrange
from sqlalchemy import select, func
from app.models.employee import Employee
from app.models.payroll_employee_tax_evidence import PayrollEmployeeTaxEvidence
from app.services.payroll_mutation_guard import serialized_payroll_mutation
from app.models.payroll_psp import PayrollPSPDocument as Document, PayrollPSPClaim as Claim, PayrollPSPClaimReview as Review
from app.schemas.payroll_psp import PSPDocumentCreate, PSPClaimCreate, PSPClaimReviewCreate
from app.services.payroll_psp_proof import (canonical, digest, document_proof_body, inspect_document_content,
    claim_document_ids, claim_document_manifest, claim_payload, to_verified_claim)
from app.services.payroll_psp_resolver import EventKind, DocumentKind, PSPBlocked, NORMATIVE_2026, resolve_psp_entitlement, _ground_candidate
from app.services.payroll_psp_catalog_binding import NORMATIVE_MANIFEST_SHA256


async def _employee(db, company_id, employee_id):
    if await db.scalar(select(Employee.id).where(Employee.company_id == company_id, Employee.id == employee_id)) is None:
        raise PSPBlocked('EMPLOYEE_NOT_FOUND_IN_COMPANY')


def _row_snapshot(row):
    return canonical({column.name: getattr(row, column.name) for column in row.__table__.columns})


async def _generic_evidence(db, *, company_id, employee_id, identifier):
    row = await db.scalar(select(PayrollEmployeeTaxEvidence).where(
        PayrollEmployeeTaxEvidence.company_id == company_id,
        PayrollEmployeeTaxEvidence.employee_id == employee_id,
        PayrollEmployeeTaxEvidence.id == identifier).execution_options(populate_existing=True))
    if (row is None or row.verification_status != 'verified' or row.verified_by is None
            or row.verified_by == row.created_by or row.verified_at is None):
        raise PSPBlocked('GENERIC_EVIDENCE_REQUIRES_GENUINE_INDEPENDENT_VERIFICATION')
    return row


@serialized_payroll_mutation(PSPBlocked)
async def register_psp_document(db, *, company_id, employee_id, data, actor_id, content_bytes=None):
    data = PSPDocumentCreate.model_validate(data)
    await _employee(db, company_id, employee_id)
    content_sha256, content_size = inspect_document_content(data, content_bytes)
    source = None
    if data.source_kind == 'existing_tax_evidence':
        existing = await _generic_evidence(db, company_id=company_id, employee_id=employee_id,
                                          identifier=data.existing_tax_evidence_id)
        if any(getattr(existing, field) != getattr(data, field) for field in ('issued_on', 'valid_from', 'valid_to')):
            raise PSPBlocked('EXISTING_EVIDENCE_DATES_MUST_BE_PRESERVED')
        if data.document_number != existing.document_number:
            raise PSPBlocked('EXISTING_EVIDENCE_NUMBER_MUST_BE_PRESERVED')
        # received_on is a newly reviewed real receipt fact, never inferred
        # from issued_on/created_at of the older generic record.
        source = _row_snapshot(existing)
    body = document_proof_body(company_id=company_id, employee_id=employee_id, data=data,
        content_sha256=content_sha256, content_size=content_size, source_evidence_snapshot=source)
    fingerprint = digest(body)
    old = await db.scalar(select(Document).where(Document.company_id == company_id, Document.request_key == data.request_key))
    if old is not None:
        if old.employee_id != employee_id or old.fingerprint != fingerprint:
            raise PSPBlocked('DOCUMENT_REQUEST_KEY_CONFLICT')
        return old
    values = data.model_dump()
    values['document_kind'] = data.document_kind.value
    row = Document(company_id=company_id, employee_id=employee_id, **values,
        content_bytes=content_bytes, content_sha256=content_sha256, content_size=content_size,
        source_evidence_snapshot=source, fingerprint=fingerprint, created_by=actor_id)
    db.add(row)
    await db.flush()
    return row


async def _prior_employer_psp(db, company_id, employee_id, data, by_id, event):
    """Verify the new employer and contract without looking up any other tenant."""
    from app.models.company import Company
    from app.models.employment_contract import EmploymentContract as Contract

    facts = event.previous_psp
    registration = await db.scalar(select(Company.edrpou).where(Company.id == company_id))
    if not registration or facts.new_employer_key != 'UA:' + registration:
        raise PSPBlocked('PREVIOUS_PSP_EMPLOYER_IDENTITY_MISMATCH')
    start = await db.scalar(select(Contract.start_date).where(
        Contract.company_id == company_id, Contract.employee_id == employee_id,
        Contract.id == facts.new_contract_id, Contract.status != 'cancelled'))
    if (start != facts.new_start_date or by_id[data.facts.application_document_id].received_on < start
            or await db.scalar(select(Contract.id).where(
                Contract.company_id == company_id, Contract.employee_id == employee_id,
                Contract.start_date < start, Contract.status != 'cancelled',
                (Contract.end_date.is_(None)) | (Contract.end_date >= start)).limit(1))):
        raise PSPBlocked('PREVIOUS_PSP_NEW_EMPLOYMENT_NOT_PROVED')
    for identifier in event.document_ids:
        document = by_id[identifier]
        if (document.document_kind != DocumentKind.PRIOR_EMPLOYER_PSP.value
                or document.source_kind not in {'uploaded_copy', 'paper_archive'}
                or document.issued_on < event.occurred_on or document.received_on > data.received_on):
            raise PSPBlocked('PREVIOUS_PSP_DATED_NATIVE_EVIDENCE_REQUIRED')


async def _documents(db, *, company_id, employee_id, data):
    rows = list((await db.scalars(select(Document).where(Document.company_id == company_id,
        Document.employee_id == employee_id, Document.id.in_(claim_document_ids(data)))
        .order_by(Document.id).execution_options(populate_existing=True))).all())
    manifest = claim_document_manifest(data, rows, company_id=company_id, employee_id=employee_id)
    by_id = {row.id: row for row in rows}
    associations = [(data.facts.application_document_id, 'employee')]
    associations += [(identifier, 'employee') for ground in data.facts.grounds for identifier in ground.document_ids]
    associations += [(identifier, child.key) for child in data.facts.children for identifier in child.document_ids]
    associations += [(identifier, event.subject_key) for event in data.facts.events for identifier in event.document_ids]
    if any(by_id[identifier].subject_key != subject for identifier, subject in associations):
        raise PSPBlocked('DOCUMENT_SUBJECT_MISMATCH')
    for event in data.facts.events:
        if event.kind == EventKind.PRIOR_EMPLOYER_PSP:
            await _prior_employer_psp(db, company_id, employee_id, data, by_id, event)
    for row in rows:
        if row.source_kind == 'existing_tax_evidence':
            existing = await _generic_evidence(db, company_id=company_id, employee_id=employee_id,
                                              identifier=row.existing_tax_evidence_id)
            if _row_snapshot(existing) != row.source_evidence_snapshot:
                raise PSPBlocked('LINKED_GENERIC_EVIDENCE_CHANGED')
    return rows, manifest


async def _latest_approved(db, *, company_id, employee_id, received_through=None):
    query = select(Claim).join(Review, (Review.company_id == Claim.company_id) & (Review.claim_id == Claim.id)).where(
        Claim.company_id == company_id, Claim.employee_id == employee_id, Review.decision == 'approved')
    if received_through is not None:
        query = query.where(Claim.received_on <= received_through)
    return await db.scalar(query.order_by(Claim.revision.desc()).limit(1))


@serialized_payroll_mutation(PSPBlocked)
async def create_psp_claim(db, *, company_id, employee_id, data, actor_id):
    data = PSPClaimCreate.model_validate(data)
    await _employee(db, company_id, employee_id)
    rows, manifest = await _documents(db, company_id=company_id, employee_id=employee_id, data=data)
    payload = claim_payload(data, manifest)
    fingerprint = digest(payload)
    old = await db.scalar(select(Claim).where(Claim.company_id == company_id, Claim.request_key == data.request_key))
    if old is not None:
        if old.employee_id != employee_id or old.fingerprint != fingerprint or old.payload != payload:
            raise PSPBlocked('CLAIM_REQUEST_KEY_CONFLICT')
        return old
    previous = await _latest_approved(db, company_id=company_id, employee_id=employee_id)
    if data.supersedes_id != (previous.id if previous else None):
        raise PSPBlocked('CLAIM_MUST_SUPERSEDE_LATEST_APPROVED_FACTS')
    if previous is not None:
        from app.services.payroll_psp_claim_selection import require_event_snapshot_extension
        require_event_snapshot_extension(previous.payload['data'], data.model_dump(mode='json'))
    if previous is None and data.event_kind != 'application':
        raise PSPBlocked('INITIAL_CLAIM_REQUIRES_REAL_APPLICATION')
    if previous is not None and data.received_on < previous.received_on:
        raise PSPBlocked('CLAIM_RECEIPT_CANNOT_PRECEDE_ACCEPTED_PARENT')
    # Full factual payload can be registered even if a category is incomplete;
    # it cannot grant PSP until a reviewer validates the exact documentary set.
    revision = 1 + (await db.scalar(select(func.coalesce(func.max(Claim.revision), 0)).where(
        Claim.company_id == company_id, Claim.employee_id == employee_id)) or 0)
    row = Claim(company_id=company_id, employee_id=employee_id, revision=revision,
        supersedes_id=data.supersedes_id, received_on=data.received_on, event_kind=data.event_kind,
        payload=payload, request_key=data.request_key, fingerprint=fingerprint, created_by=actor_id)
    db.add(row)
    await db.flush()
    return row


async def _claim_source(db, *, company_id, claim_id):
    row = await db.scalar(select(Claim).where(Claim.company_id == company_id, Claim.id == claim_id)
                          .execution_options(populate_existing=True))
    if row is None:
        raise PSPBlocked('PSP_CLAIM_NOT_FOUND')
    payload = row.payload
    if payload.get('schema') != 'psp-claim-facts-v1' or digest(payload) != row.fingerprint:
        raise PSPBlocked('CLAIM_FINGERPRINT_MISMATCH')
    data = PSPClaimCreate.model_validate(payload['data'])
    if (data.supersedes_id != row.supersedes_id or data.request_key != row.request_key
            or data.received_on != row.received_on or data.event_kind != row.event_kind):
        raise PSPBlocked('CLAIM_NATIVE_PAYLOAD_MISMATCH')
    rows, manifest = await _documents(db, company_id=company_id, employee_id=row.employee_id, data=data)
    if manifest != payload.get('document_manifest') or digest(manifest) != payload.get('document_manifest_sha256'):
        raise PSPBlocked('CLAIM_DOCUMENTS_CHANGED_AFTER_REGISTRATION')
    return row, data, rows, manifest


@serialized_payroll_mutation(PSPBlocked)
async def review_psp_claim(db, *, company_id, claim_id, data, actor_id,
                           normative_manifest_sha256=NORMATIVE_MANIFEST_SHA256):
    """Catalog identity is server registry input and must match its exact bytes."""
    review_data = PSPClaimReviewCreate.model_validate(data)
    row, claim_data, rows, manifest = await _claim_source(db, company_id=company_id, claim_id=claim_id)
    if row.created_by == actor_id:
        raise PSPBlocked('INDEPENDENT_CLAIM_REVIEWER_REQUIRED')
    if normative_manifest_sha256 != NORMATIVE_MANIFEST_SHA256:
        raise PSPBlocked('UNREGISTERED_NORMATIVE_MANIFEST')
    old = await db.scalar(select(Review).where(Review.company_id == company_id, Review.claim_id == claim_id))
    if old is not None:
        if (old.reviewed_by != actor_id or old.decision != review_data.decision
                or old.review_month != review_data.review_month or old.review_reference != review_data.review_reference
                or old.reviewed_fingerprint != row.fingerprint or old.document_manifest != manifest
                or old.document_manifest_sha256 != digest(manifest)
                or old.normative_manifest_sha256 != normative_manifest_sha256):
            raise PSPBlocked('CLAIM_REVIEW_IS_ALREADY_IMMUTABLE')
        return old
    if review_data.decision == 'approved':
        previous = await _latest_approved(db, company_id=company_id, employee_id=row.employee_id)
        if row.supersedes_id != (previous.id if previous else None):
            raise PSPBlocked('STALE_CLAIM_REVIEW_PARENT')
        if previous is not None:
            from app.services.payroll_psp_claim_selection import require_event_snapshot_extension
            require_event_snapshot_extension(previous.payload['data'], claim_data.model_dump(mode='json'))
        verified = to_verified_claim(claim_id=row.id, company_id=company_id,
            employee_id=row.employee_id, data=claim_data, rows=rows)
        # Validate all category documents even if a budget-income prohibition
        # would make the final monetary result zero. Review is of real facts.
        month = review_data.review_month
        end = date(month.year, month.month, monthrange(month.year, month.month)[1])
        resolve_psp_entitlement(income_month=month, company_id=company_id, employee_id=row.employee_id,
                                claim=verified, incomes=())
        # A reviewed signed withdrawal relinquishes the previous entitlement;
        # it does not require renewal of the category being given up.
        if claim_data.event_kind != 'withdrawal':
            for ground in verified.grounds:
                _ground_candidate(verified, ground, month, end, NORMATIVE_2026, NORMATIVE_2026.base * 0)
    review = Review(company_id=company_id, claim_id=claim_id, **review_data.model_dump(),
        reviewed_fingerprint=row.fingerprint, document_manifest=manifest,
        document_manifest_sha256=digest(manifest), normative_version=NORMATIVE_2026.version,
        normative_manifest_sha256=normative_manifest_sha256, reviewed_by=actor_id)
    db.add(review)
    await db.flush()
    return review


async def load_approved_psp_claim(db, *, company_id, employee_id, income_month, claim_id=None):
    from app.services.payroll_psp_claim_context import load_approved_psp_claim_context
    return (await load_approved_psp_claim_context(db, company_id=company_id,
        employee_id=employee_id, income_month=income_month, claim_id=claim_id)).verified_claim

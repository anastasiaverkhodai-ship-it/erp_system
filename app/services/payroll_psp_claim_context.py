"""Proposed native selector integration; ONLY /tmp until root ports/reviews.

Destination app/services/payroll_psp_claim_context.py. Existing service wrapper
delegates here via a function-local import to avoid a module import cycle.
"""
from dataclasses import dataclass, replace
from datetime import date
from sqlalchemy import select
from app.models.payroll_psp import PayrollPSPClaim as Claim, PayrollPSPClaimReview as Review
from app.services.payroll_psp_claim_service import _claim_source
from app.services.payroll_psp_claim_selection import ClaimSelectionRecord, select_claim_context, review_context_sha256
from app.services.payroll_psp_proof import digest, to_verified_claim, reviewed_withdrawal_effective_month
from app.services.payroll_psp_resolver import VerifiedClaim, VerifiedEvent, EventKind, Category, PSPBlocked
from app.services.payroll_psp_catalog_binding import NORMATIVE_VERSION, NORMATIVE_MANIFEST_SHA256


@dataclass(frozen=True)
class PSPApprovedClaimContext:
    verified_claim: VerifiedClaim | None
    proof: dict


async def load_approved_psp_claim_context(db, *, company_id, employee_id, income_month, claim_id=None):
    if type(income_month) is not date or income_month.day != 1:
        raise PSPBlocked('INCOME_MONTH_MUST_START_ON_FIRST_DAY')
    claims = list((await db.scalars(select(Claim).where(Claim.company_id == company_id,
        Claim.employee_id == employee_id).order_by(Claim.revision))).all())
    reviews = list((await db.scalars(select(Review).where(Review.company_id == company_id,
        Review.claim_id.in_([row.id for row in claims])))).all()) if claims else []
    reviews_by_claim = {row.claim_id: row for row in reviews}
    accepted = [row for row in claims if row.id in reviews_by_claim
                and reviews_by_claim[row.id].decision == 'approved']
    anchor_id = accepted[-1].id if accepted else None
    approved, pending, loaded = [], [], {}
    for raw_row in claims:
        identifier = raw_row.id
        review = reviews_by_claim.get(identifier)
        if review is not None and review.decision == 'rejected':
            continue
        if review is None and raw_row.supersedes_id != anchor_id:
            continue  # do not validate changed proof on an already-stale draft
        row, data, documents, manifest = await _claim_source(db, company_id=company_id, claim_id=identifier)
        if row.employee_id != employee_id:
            raise PSPBlocked('CLAIM_OWNERSHIP_MISMATCH')
        by_document = {document.id: document for document in documents}
        application = by_document[data.facts.application_document_id]
        if application.document_kind != 'application' or application.subject_key != 'employee':
            raise PSPBlocked('APPLICATION_DOCUMENT_REQUIRED')
        if review is not None and (
                review.decision != 'approved' or review.reviewed_by == row.created_by
                or review.reviewed_fingerprint != row.fingerprint
                or review.document_manifest != manifest or review.document_manifest_sha256 != digest(manifest)
                or review.normative_version != NORMATIVE_VERSION
                or review.normative_manifest_sha256 != NORMATIVE_MANIFEST_SHA256):
            raise PSPBlocked('EXACT_INDEPENDENT_CLAIM_REVIEW_REQUIRED')
        withdrawal_month = None
        if data.event_kind == 'withdrawal':
            try:
                withdrawal_month = reviewed_withdrawal_effective_month(data, documents)
            except PSPBlocked:
                if review is not None:
                    raise
                # An incomplete pending instruction blocks from receipt until
                # independently clarified; it does not invent an effective date.
        record = ClaimSelectionRecord(row.id, row.revision, row.supersedes_id, row.received_on,
            row.event_kind, application.received_on, data.model_dump(mode='json'), row.fingerprint,
            review.id if review else None, review.reviewed_fingerprint if review else None, digest(manifest),
            review_context_sha256({column.name: getattr(review, column.name)
                                   for column in review.__table__.columns}) if review else None,
            review.normative_manifest_sha256 if review else None, withdrawal_month)
        (approved if review else pending).append(record)
        loaded[row.id] = (row, data, documents, by_document)
    proof = select_claim_context(income_month=income_month, approved=approved, pending=pending,
                                 expected_anchor=claim_id)
    proof.update(company_id=company_id, employee_id=employee_id)
    from app.services.payroll_psp_employment_episodes import load_employment_episode_proof, verified_employment_episode
    employment = await load_employment_episode_proof(db, company_id=company_id, employee_id=employee_id,
        income_month=income_month, claim_context=proof,
        approved_claims={item.id: loaded[item.id][1].model_dump(mode='json') for item in approved})
    if employment is not None:
        proof.update(schema='psp-approved-claim-context-v3', employment_episode=employment)
    selected_id = proof['entitlement_claim_id']
    if selected_id is None:
        from app.services.payroll_psp_restoration_service import augment_restoration_context
        return await augment_restoration_context(db, company_id=company_id, employee_id=employee_id, income_month=income_month, context=PSPApprovedClaimContext(None, proof))
    row, data, documents, _ = loaded[selected_id]
    verified = to_verified_claim(claim_id=row.id, company_id=company_id, employee_id=employee_id,
                                 data=data, rows=documents)
    events = []
    for event in proof['lifecycle_events']:
        source_row, source_data, _, source_documents = loaded[event['source_claim_id']]
        day = date.fromisoformat(event['occurred_on'])
        for identifier in event['document_ids']:
            document = source_documents[identifier]
            if document.subject_key != event.get('subject_key', 'employee') or document.issued_on < day:
                raise PSPBlocked('EVENT_DOCUMENT_FACT_MISMATCH')
        events.append(VerifiedEvent(EventKind(event['kind']), day,
            event.get('subject_key', 'employee'), Category(event['category']) if event.get('category') else None,
            f"native-claim:{source_row.id};documents:" + ','.join(map(str, sorted(event['document_ids'])))))
    from app.services.payroll_psp_restoration_service import augment_restoration_context
    context=PSPApprovedClaimContext(replace(verified, events=tuple(events),
        employment_episode=verified_employment_episode(employment) if employment else None), proof)
    return await augment_restoration_context(db, company_id=company_id, employee_id=employee_id, income_month=income_month, context=context)

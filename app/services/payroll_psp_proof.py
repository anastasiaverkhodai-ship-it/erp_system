"""Pure native-document/claim proof helpers; no database or filesystem access."""
from datetime import date, datetime
from decimal import Decimal
from enum import Enum
import hashlib
import json

from app.schemas.payroll_psp import PSPDocumentCreate, PSPClaimCreate
from app.services.payroll_psp_resolver import (VerifiedClaim, VerifiedChild, VerifiedGround, VerifiedDocument,
                          VerifiedEvent, DocumentKind, EventKind, PSPBlocked)

MAX_DOCUMENT_BYTES = 8 * 1024 * 1024


def canonical(value):
    if isinstance(value, Enum):
        return canonical(value.value)
    if value is None or type(value) in (str, int, bool):
        return value
    if isinstance(value, (date, datetime)):
        return value.isoformat()
    if isinstance(value, Decimal) and value.is_finite():
        return str(value)
    if isinstance(value, (tuple, list)):
        return [canonical(item) for item in value]
    if isinstance(value, dict):
        return {str(key): canonical(item) for key, item in sorted(value.items())}
    raise PSPBlocked('UNSUPPORTED_PROOF_VALUE')


def digest(value):
    return hashlib.sha256(json.dumps(canonical(value), ensure_ascii=False,
                                    sort_keys=True, separators=(',', ':')).encode()).hexdigest()


def inspect_document_content(data: PSPDocumentCreate, content: bytes | None):
    if data.source_kind != 'uploaded_copy':
        if content is not None:
            raise PSPBlocked('DOCUMENT_SOURCE_CANNOT_ACCEPT_BYTES')
        return None, None
    if type(content) is not bytes or not 1 <= len(content) <= MAX_DOCUMENT_BYTES:
        raise PSPBlocked('DOCUMENT_BYTES_REQUIRED_OR_TOO_LARGE')
    signatures = {'application/pdf': b'%PDF-', 'image/png': b'\x89PNG\r\n\x1a\n', 'image/jpeg': b'\xff\xd8\xff'}
    if data.content_media_type == 'text/plain':
        try:
            text = content.decode('utf-8')
        except UnicodeDecodeError as exc:
            raise PSPBlocked('DOCUMENT_TEXT_MUST_BE_UTF8') from exc
        if not text.strip() or '\x00' in text:
            raise PSPBlocked('INVALID_PLAIN_TEXT_DOCUMENT')
    elif not content.startswith(signatures[data.content_media_type]):
        raise PSPBlocked('DOCUMENT_CONTENT_TYPE_MISMATCH')
    # Signature/UTF8 checks do not authenticate the document's truth/signature.
    # The independent claim reviewer still checks its factual content.
    return hashlib.sha256(content).hexdigest(), len(content)


def document_proof_body(*, company_id, employee_id, data, content_sha256, content_size,
                        source_evidence_snapshot=None):
    return canonical(dict(company_id=company_id, employee_id=employee_id,
        data=data.model_dump(mode='json'), content_sha256=content_sha256,
        content_size=content_size, source_evidence_snapshot=source_evidence_snapshot))


def document_data_from_row(row):
    return PSPDocumentCreate.model_validate({field: getattr(row, field) for field in PSPDocumentCreate.model_fields})


def document_manifest_entry(row):
    data = document_data_from_row(row)
    sha, size = inspect_document_content(data, row.content_bytes)
    if sha != row.content_sha256 or size != row.content_size:
        raise PSPBlocked('DOCUMENT_BYTES_FINGERPRINT_MISMATCH')
    body = document_proof_body(company_id=row.company_id, employee_id=row.employee_id,
        data=data, content_sha256=sha, content_size=size, source_evidence_snapshot=row.source_evidence_snapshot)
    if digest(body) != row.fingerprint:
        raise PSPBlocked('DOCUMENT_METADATA_FINGERPRINT_MISMATCH')
    # Never return stored bytes to a normal JSON response/claim proof.
    return dict(id=row.id, fingerprint=row.fingerprint, body=body)


def claim_document_ids(data: PSPClaimCreate):
    facts = data.facts
    return sorted({facts.application_document_id, *(identifier for group in
        [*facts.grounds, *facts.children, *facts.events] for identifier in group.document_ids)})


def _check_child_event_proof(data: PSPClaimCreate, rows):
    """PCU 169.3.3. A verified past event, never a unilateral declaration.

    The native document records a specific child's effective event date in
    valid_from. Issuance and receipt are separate facts. The reviewer must
    verify its evidentiary value before the claim can affect payroll.
    """
    by_id = {row.id: row for row in rows}
    children = {child.key: child for child in data.facts.children}
    for event in data.facts.events:
        if event.kind != EventKind.CHILD_RELINQUISHED:
            continue
        child = children.get(event.subject_key)
        if (event.category is not None or event.subject_key == 'employee'
                or child is None or child.relationship != 'parent' or child.born_on > event.occurred_on):
            raise PSPBlocked('CHILD_RELINQUISHMENT_REQUIRES_IDENTIFIED_PARENT_AND_CHILD')
        for identifier in event.document_ids:
            doc = by_id[identifier]
            if (doc.document_kind != DocumentKind.CHILD_RELINQUISHMENT.value
                    or doc.source_kind not in {'uploaded_copy', 'paper_archive'}
                    or not (doc.document_number or '').strip()
                    or doc.subject_key != event.subject_key or doc.valid_from != event.occurred_on
                    or doc.issued_on < event.occurred_on or doc.received_on > data.received_on):
                raise PSPBlocked('CHILD_RELINQUISHMENT_REQUIRES_DATED_NATIVE_PROOF')


def claim_document_manifest(data, rows, *, company_id, employee_id):
    wanted = claim_document_ids(data)
    if (len(rows) != len(wanted) or sorted(row.id for row in rows) != wanted
            or any(row.company_id != company_id or row.employee_id != employee_id for row in rows)):
        raise PSPBlocked('DOCUMENT_MEMBERSHIP_OR_OWNERSHIP_MISMATCH')
    _check_child_event_proof(data, rows)
    return dict(schema='psp-document-manifest-v1', company_id=company_id, employee_id=employee_id,
                documents=[document_manifest_entry(row) for row in sorted(rows, key=lambda row: row.id)])


def claim_payload(data, manifest):
    return dict(schema='psp-claim-facts-v1', data=data.model_dump(mode='json'),
                document_manifest=manifest, document_manifest_sha256=digest(manifest))


def reviewed_withdrawal_effective_month(data: PSPClaimCreate, rows):
    """Use the first month expressly stated in a real withdrawal document.

    This bounded flow accepts prospective voluntary withdrawal. A missing
    effective month or retroactive request needs a separate reviewed correction;
    neither receipt nor issue date is silently substituted for that instruction.
    The independent reviewer verifies the statement against retained content.
    """
    by_id = {row.id: row for row in rows}
    document = by_id.get(data.facts.application_document_id)
    if (data.event_kind != 'withdrawal' or data.supersedes_id is None
            or data.facts.employer_elected is not False or document is None
            or document.document_kind != 'application' or document.subject_key != 'employee'
            or document.received_on != data.received_on or document.valid_to is not None):
        raise PSPBlocked('EXACT_SIGNED_WITHDRAWAL_STATEMENT_REQUIRED')
    effective = document.valid_from
    if (type(effective) is not date or effective.day != 1
            or effective < data.received_on.replace(day=1)):
        raise PSPBlocked('EXPLICIT_PROSPECTIVE_WITHDRAWAL_MONTH_REQUIRED')
    return effective


def to_verified_claim(*, claim_id, company_id, employee_id, data: PSPClaimCreate, rows):
    """Normalize already-loaded native facts; caller must require approved review."""
    if data.event_kind == 'restoration_evidence':
        raise PSPBlocked('UNIMPLEMENTED_PSP_LIFECYCLE_BRANCH', data.event_kind)
    if data.event_kind == 'withdrawal':
        reviewed_withdrawal_effective_month(data, rows)
    by_id = {row.id: row for row in rows}
    def doc(identifier):
        row = by_id[identifier]
        return VerifiedDocument(str(row.id), DocumentKind(row.document_kind), row.issued_on,
            row.received_on, row.subject_key, row.valid_from, row.valid_to, row.valid_to_reason)
    application = doc(data.facts.application_document_id)
    if application.kind != DocumentKind.APPLICATION or application.subject_key != 'employee':
        raise PSPBlocked('APPLICATION_DOCUMENT_REQUIRED')
    if data.event_kind in {'application', 'change'} and application.received_on != data.received_on:
        raise PSPBlocked('APPLICATION_RECEIPT_MISMATCH')
    if any(row.received_on > data.received_on for row in rows):
        raise PSPBlocked('CLAIM_PRECEDES_RECEIPT_OF_ITS_DOCUMENTS')
    facts = data.facts
    children = tuple(VerifiedChild(child.key, child.born_on, child.relationship,
        child.was_maintained_in_eligible_period, child.disabled_during_eligible_period,
        tuple(doc(identifier) for identifier in child.document_ids)) for child in facts.children)
    grounds = tuple(VerifiedGround(ground.category, ground.status,
        tuple(doc(identifier) for identifier in ground.document_ids), tuple(ground.child_keys),
        ground.began_on, ground.not_in_registered_marriage) for ground in facts.grounds)
    events = tuple(VerifiedEvent(event.kind, event.occurred_on, event.subject_key, event.category,
        proof_id='native-documents:' + ','.join(map(str, sorted(event.document_ids)))) for event in facts.events)
    for event in facts.events:
        if any(by_id[identifier].subject_key != event.subject_key for identifier in event.document_ids):
            raise PSPBlocked('EVENT_DOCUMENT_SUBJECT_MISMATCH')
        if any(by_id[identifier].issued_on < event.occurred_on for identifier in event.document_ids):
            raise PSPBlocked('EVENT_DOCUMENT_PRECEDES_FACT')
    return VerifiedClaim(company_id, employee_id, str(claim_id), application.received_on,
        application, facts.employer_elected, grounds, children, facts.threshold_multiplier_elected,
        facts.other_parent_not_using_multiplier, facts.prohibited_simultaneous_budget_income, events)

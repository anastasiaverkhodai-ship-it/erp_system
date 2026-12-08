"""Pure selection of approved application facts plus known dated lifecycle facts.

Native review/document validation happens before constructing these records.
No registration/review timestamp is substituted for legal occurrence/receipt.
"""
from dataclasses import dataclass
from datetime import date, datetime, timezone
from calendar import monthrange
import json

from app.services.payroll_psp_proof import digest
from app.services.payroll_psp_resolver import EventKind, NEXT_MONTH_LOSS, Category, PSPBlocked


@dataclass(frozen=True)
class ClaimSelectionRecord:
    id: int
    revision: int
    supersedes_id: int | None
    received_on: date
    event_kind: str
    application_received_on: date
    data: dict
    claim_fingerprint: str
    review_id: int | None
    review_fingerprint: str | None
    document_manifest_sha256: str
    review_sha256: str | None = None
    normative_manifest_sha256: str | None = None
    withdrawal_effective_month: date | None = None


def _month(day):
    return day.replace(day=1)


def review_context_sha256(values):
    """New context proof uses UTC independently of PostgreSQL session timezone."""
    values = dict(values)
    reviewed_at = values.get('reviewed_at')
    if not isinstance(reviewed_at, datetime) or reviewed_at.utcoffset() is None:
        raise PSPBlocked('REVIEW_TIMESTAMP_MUST_BE_TIMEZONE_AWARE')
    values['reviewed_at'] = reviewed_at.astimezone(timezone.utc)
    return digest(values)


def _day(value):
    return value if type(value) is date else date.fromisoformat(value)


def _next_month(day):
    return date(day.year + (day.month == 12), 1 if day.month == 12 else day.month + 1, 1)


def event_effective_month(event):
    day, kind = _day(event['occurred_on']), EventKind(event['kind'])
    if kind == EventKind.STATUS_LOST:
        category = Category(event['category']) if event.get('category') else None
        return _next_month(day) if category in NEXT_MONTH_LOSS else _month(day)
    if kind in {EventKind.TERMINATION, EventKind.EMPLOYEE_DEATH, EventKind.RESIDENCY_LOST}:
        return _next_month(day)
    if kind == EventKind.CHILD_DEATH:
        return date(day.year + 1, 1, 1)
    # Explicit same-month losses/violation. Ambiguous remarriage/child-status
    # transitions block from this earliest potentially affected month.
    return _month(day)


def _event_key(event):
    # Canonical semantic fact; document identity is retained independently in
    # provenance and cannot change the event's occurrence date on a later claim.
    return digest({key: event.get(key) for key in ('kind', 'occurred_on', 'subject_key', 'category')})


def require_event_snapshot_extension(previous_data, new_data):
    """Event-only updates may append proofs/events, never rewrite entitlement."""
    if new_data['event_kind'] in {'application', 'change'}:
        before, after = dict(previous_data['facts']), dict(new_data['facts'])
        before.pop('events', None)
        after.pop('events', None)
        if (before['application_document_id'] == after['application_document_id']
                and before != after):
            raise PSPBlocked('CHANGED_ENTITLEMENT_REQUIRES_NEW_APPLICATION')
        return
    if new_data['event_kind'] == 'withdrawal':
        before, after = dict(previous_data['facts']), dict(new_data['facts'])
        old_application = before.pop('application_document_id')
        new_application = after.pop('application_document_id')
        before.pop('employer_elected')
        elected = after.pop('employer_elected')
        if old_application == new_application or elected is not False or before != after:
            raise PSPBlocked('WITHDRAWAL_CHANGED_FACTS_OR_REUSED_APPLICATION')
        return
    if new_data['event_kind'] not in {'status_event', 'violation_notice'}:
        return
    old, new = previous_data['facts'], new_data['facts']
    def normalized(facts):
        result = json.loads(json.dumps(facts))
        result.pop('events', None)
        result['grounds'] = sorted(result['grounds'], key=lambda row: row['category'])
        result['children'] = sorted(result.get('children', []), key=lambda row: row['key'])
        for item in [*result['grounds'], *result['children']]:
            item.pop('document_ids', None)
        return result
    if normalized(old) != normalized(new):
        raise PSPBlocked('EVENT_SNAPSHOT_CHANGED_ENTITLEMENT_FACTS')
    for collection, key in (('grounds', 'category'), ('children', 'key')):
        before = {item[key]: item for item in old.get(collection, [])}
        for item in new.get(collection, []):
            if not set(before[item[key]].get('document_ids', [])) <= set(item.get('document_ids', [])):
                raise PSPBlocked('EVENT_SNAPSHOT_REMOVED_PREVIOUS_DOCUMENTS')
    previous_events = {digest(item) for item in old.get('events', [])}
    if not previous_events <= {digest(item) for item in new.get('events', [])}:
        raise PSPBlocked('EVENT_SNAPSHOT_REMOVED_PREVIOUS_EVENTS')


def select_claim_context(*, income_month, approved, pending=(), expected_anchor=None):
    """Return deterministic native proof; callers construct the VerifiedClaim."""
    if type(income_month) is not date or income_month.day != 1:
        raise PSPBlocked('INCOME_MONTH_MUST_START_ON_FIRST_DAY')
    end = date(income_month.year, income_month.month, monthrange(income_month.year, income_month.month)[1])
    records = sorted(approved, key=lambda row: row.revision)
    by_id, previous = {}, None
    child_identities = {}
    for record in records:
        if (record.id in by_id or record.review_id is None or record.review_fingerprint != record.claim_fingerprint
                or record.supersedes_id != (previous.id if previous else None)
                or (previous and (record.revision <= previous.revision or record.received_on < previous.received_on))):
            raise PSPBlocked('INVALID_APPROVED_CLAIM_LINEAGE')
        if previous:
            require_event_snapshot_extension(previous.data, record.data)
        for child in record.data['facts'].get('children', []):
            identity = child_identities.setdefault(child['key'], child['born_on'])
            if identity != child['born_on']:
                raise PSPBlocked('CHILD_IDENTITY_CHANGED_ACROSS_CLAIMS')
        by_id[record.id], previous = record, record
    anchor = records[-1] if records else None
    if expected_anchor is not None and (anchor is None or expected_anchor != anchor.id):
        raise PSPBlocked('PSP_CONTEXT_ANCHOR_IS_NOT_LATEST_APPROVED')
    # A later accepted application must not backdate fresh eligibility into a
    # month before its actual receipt. Event-only snapshots retain prior facts.
    withdrawals = {}
    for record in records:
        if record.event_kind != 'withdrawal':
            continue
        effective = record.withdrawal_effective_month
        if (record.supersedes_id is None or type(effective) is not date or effective.day != 1
                or effective < _month(record.received_on)
                or record.data['facts']['employer_elected'] is not False):
            raise PSPBlocked('EXPLICIT_PROSPECTIVE_WITHDRAWAL_MONTH_REQUIRED')
        withdrawals[record.data['facts']['application_document_id']] = effective
    def effective_withdrawal(record):
        return withdrawals.get(record.data['facts']['application_document_id'])
    eligible = [record for record in records if record.application_received_on <= end
                and record.event_kind in {'application', 'change', 'status_event', 'violation_notice', 'withdrawal'}
                and (effective_withdrawal(record) is None or effective_withdrawal(record) <= income_month)]
    entitlement = eligible[-1] if eligible else None
    approved_events = {_event_key(event) for record in records
                       for event in record.data['facts'].get('events', [])}
    for record in pending:
        if record.supersedes_id != (anchor.id if anchor else None):
            continue  # stale competing draft cannot supersede the accepted head
        relevant_application = (record.event_kind in {'application', 'change'}
                                and record.application_received_on <= end)
        relevant_event = any(_event_key(event) not in approved_events
                             and event_effective_month(event) <= income_month
                             for event in record.data['facts'].get('events', []))
        # A pending supplementary proof matters from receipt, not from the
        # original application's old date. Its absence cannot erase old proof.
        relevant_supplement = (record.event_kind in {'status_event', 'violation_notice'}
                               and record.received_on <= end)
        pending_withdrawal = (record.event_kind == 'withdrawal' and record.received_on <= end
            and (record.withdrawal_effective_month is None or record.withdrawal_effective_month <= income_month))
        unsupported_action = record.event_kind == 'restoration_evidence' and record.received_on <= end
        if relevant_application or relevant_event or relevant_supplement or pending_withdrawal or unsupported_action:
            raise PSPBlocked('PENDING_PSP_FACTS_REQUIRE_INDEPENDENT_REVIEW')
    contributing = {entitlement.id} if entitlement else set()
    events, document_events = {}, {}
    for record in records:
        if record.event_kind == 'restoration_evidence' and record.received_on <= end:
            raise PSPBlocked('UNIMPLEMENTED_PSP_LIFECYCLE_BRANCH', record.event_kind)
        for event in record.data['facts'].get('events', []):
            if _day(event['occurred_on']) > end:
                continue
            key = _event_key(event)
            for identifier in event['document_ids']:
                # The same factual event can be restated in a complete snapshot;
                # changing its date/status while reusing its proof is a conflict.
                doc_key = (identifier, event['kind'], event.get('subject_key', 'employee'))
                old_key = document_events.setdefault(doc_key, key)
                if old_key != key:
                    raise PSPBlocked('CONFLICTING_LIFECYCLE_EVENT_DOCUMENT')
            existing = events.get(key)
            if existing is None:
                events[key] = dict(event, source_claim_id=record.id, source_review_id=record.review_id,
                    source_claim_fingerprint=record.claim_fingerprint,
                    document_manifest_sha256=record.document_manifest_sha256, event_sha256=key)
                contributing.add(record.id)
    def reference(record):
        value = dict(claim_id=record.id, revision=record.revision, supersedes_id=record.supersedes_id,
            received_on=record.received_on.isoformat(), application_received_on=record.application_received_on.isoformat(),
            claim_fingerprint=record.claim_fingerprint, review_id=record.review_id,
            reviewed_fingerprint=record.review_fingerprint, review_sha256=record.review_sha256,
            document_manifest_sha256=record.document_manifest_sha256,
            normative_manifest_sha256=record.normative_manifest_sha256)
        if withdrawals:
            value['withdrawal_effective_month'] = (effective_withdrawal(record).isoformat()
                                                    if effective_withdrawal(record) else None)
        return value
    return dict(schema='psp-approved-claim-context-v2' if withdrawals else 'psp-approved-claim-context-v1',
        income_month=income_month.isoformat(),
        anchor_id=anchor.id if anchor else None, entitlement_claim_id=entitlement.id if entitlement else None,
        approved_lineage=[reference(record) for record in records],
        contributing_claims=[reference(record) for record in records if record.id in contributing],
        lifecycle_events=[events[key] for key in sorted(events)])

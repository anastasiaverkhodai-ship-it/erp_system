import copy
from datetime import date, datetime, timezone, timedelta
from dataclasses import replace
import unittest
from app.services.payroll_psp_claim_selection import ClaimSelectionRecord as Record, select_claim_context, require_event_snapshot_extension, review_context_sha256
from app.services.payroll_psp_resolver import PSPBlocked


def record(identifier=1, parent=None, *, receipt=date(2026, 1, 3), application=date(2026, 1, 3),
           kind='application', events=(), approved=True):
    return Record(identifier, identifier, parent, receipt, kind, application,
        dict(event_kind=kind, facts=dict(application_document_id=10, employer_elected=True,
            grounds=[dict(category='base', document_ids=[])], children=[], events=list(events))),
        'f' * 64, identifier if approved else None, 'f' * 64 if approved else None, 'd' * 64,
        'e' * 64 if approved else None, 'a' * 64 if approved else None)


def violation(day='2026-10-12'):
    return dict(kind='verified_169_2_4_violation', occurred_on=day, subject_key='employee', category=None,
                document_ids=[50])


class SelectionTests(unittest.TestCase):
    def blocked(self, code, function):
        with self.assertRaises(PSPBlocked) as caught:
            function()
        self.assertEqual(caught.exception.code, code)

    def test_review_context_fingerprint_has_timezone_independent_timestamp(self):
        utc = datetime(2026, 12, 8, 10, 4, 3, 120000, tzinfo=timezone.utc)
        plus_two = utc.astimezone(timezone(timedelta(hours=2)))
        self.assertEqual(review_context_sha256(dict(id=1, reviewed_at=utc)),
                         review_context_sha256(dict(id=1, reviewed_at=plus_two)))
        self.assertNotEqual(review_context_sha256(dict(id=1, reviewed_at=utc)),
                            review_context_sha256(dict(id=1, reviewed_at=utc.replace(microsecond=0))))

    def test_review_context_rejects_timezone_ambiguous_timestamp(self):
        self.blocked('REVIEW_TIMESTAMP_MUST_BE_TIMEZONE_AWARE', lambda: review_context_sha256(
            dict(id=1, reviewed_at=datetime(2026, 12, 8, 10, 4, 3))))

    def test_december_recorded_october_violation_is_in_november_context(self):
        first = record()
        later = record(2, 1, receipt=date(2026, 12, 3), kind='violation_notice', events=(violation(),))
        result = select_claim_context(income_month=date(2026, 11, 1), approved=(first, later))
        self.assertEqual(result['anchor_id'], 2)
        self.assertEqual(result['entitlement_claim_id'], 2)
        self.assertEqual(result['lifecycle_events'][0]['occurred_on'], '2026-10-12')

    def test_new_december_application_does_not_replace_old_november_entitlement(self):
        first = record()
        new = record(2, 1, receipt=date(2026, 12, 3), application=date(2026, 12, 3), kind='change', events=(violation(),))
        new.data['facts']['application_document_id'] = 20
        new.data['facts']['grounds'] = [dict(category='highest_awards', status='hero_ukraine', document_ids=[60])]
        result = select_claim_context(income_month=date(2026, 11, 1), approved=(first, new))
        self.assertEqual(result['entitlement_claim_id'], 1)
        self.assertEqual(result['anchor_id'], 2)
        self.assertEqual({row['claim_id'] for row in result['contributing_claims']}, {1, 2})
        self.assertEqual(len(result['lifecycle_events']), 1)

    def test_explicit_old_anchor_cannot_hide_new_known_violation(self):
        first = record()
        later = record(2, 1, receipt=date(2026, 12, 3), kind='violation_notice', events=(violation(),))
        self.blocked('PSP_CONTEXT_ANCHOR_IS_NOT_LATEST_APPROVED', lambda: select_claim_context(
            income_month=date(2026, 11, 1), approved=(first, later), expected_anchor=1))

    def test_pending_late_violation_blocks_affected_historical_month(self):
        first = record()
        pending = record(2, 1, receipt=date(2026, 12, 3), kind='violation_notice', events=(violation(),), approved=False)
        self.blocked('PENDING_PSP_FACTS_REQUIRE_INDEPENDENT_REVIEW', lambda: select_claim_context(
            income_month=date(2026, 11, 1), approved=(first,), pending=(pending,)))
        earlier = select_claim_context(income_month=date(2026, 9, 1), approved=(first,), pending=(pending,))
        self.assertEqual(earlier['entitlement_claim_id'], 1)

    def test_pending_status_loss_uses_legal_next_month_not_receipt(self):
        event = dict(kind='status_lost', occurred_on='2026-10-12', subject_key='employee',
                     category='disability_i_ii', document_ids=[50])
        first = record()
        pending = record(2, 1, receipt=date(2026, 12, 3), kind='status_event', events=(event,), approved=False)
        self.assertEqual(select_claim_context(income_month=date(2026, 10, 1), approved=(first,),
            pending=(pending,))['entitlement_claim_id'], 1)
        self.blocked('PENDING_PSP_FACTS_REQUIRE_INDEPENDENT_REVIEW', lambda: select_claim_context(
            income_month=date(2026, 11, 1), approved=(first,), pending=(pending,)))

    def test_future_application_draft_does_not_block_old_month(self):
        first = record()
        pending = record(2, 1, receipt=date(2026, 12, 3), application=date(2026, 12, 3), kind='change', approved=False)
        self.assertEqual(select_claim_context(income_month=date(2026, 11, 1), approved=(first,),
            pending=(pending,))['entitlement_claim_id'], 1)

    def test_future_draft_copied_approved_event_does_not_block_old_month(self):
        first = record(events=(violation('2026-08-12'),))
        pending = record(2, 1, receipt=date(2026, 12, 3), application=date(2026, 12, 3),
                         kind='change', events=(violation('2026-08-12'),), approved=False)
        result = select_claim_context(income_month=date(2026, 11, 1), approved=(first,), pending=(pending,))
        self.assertEqual(result['entitlement_claim_id'], 1)
        self.assertEqual(result['lifecycle_events'][0]['occurred_on'], '2026-08-12')

    def test_future_draft_changed_approved_event_remains_blocking(self):
        first = record(events=(violation('2026-08-12'),))
        pending = record(2, 1, receipt=date(2026, 12, 3), application=date(2026, 12, 3),
                         kind='change', events=(violation('2026-08-13'),), approved=False)
        self.blocked('PENDING_PSP_FACTS_REQUIRE_INDEPENDENT_REVIEW', lambda: select_claim_context(
            income_month=date(2026, 11, 1), approved=(first,), pending=(pending,)))

    def test_stale_competing_draft_does_not_block_accepted_successor(self):
        first, accepted = record(), record(2, 1, kind='change')
        stale = record(3, 1, kind='change', approved=False)
        self.assertEqual(select_claim_context(income_month=date(2026, 11, 1), approved=(first, accepted),
            pending=(stale,))['anchor_id'], 2)

    def test_event_only_update_cannot_rewrite_election_or_grounds(self):
        before = record().data
        after = record(2, 1, kind='status_event').data
        after['facts']['employer_elected'] = False
        self.blocked('EVENT_SNAPSHOT_CHANGED_ENTITLEMENT_FACTS',
                     lambda: require_event_snapshot_extension(before, after))

    def test_document_renewal_appends_proof_without_requiring_new_application(self):
        before = record().data
        before['facts']['grounds'][0]['document_ids'] = [10]
        after = copy.deepcopy(before)
        after['event_kind'] = 'status_event'
        after['facts']['grounds'][0]['document_ids'] = [10, 20]
        require_event_snapshot_extension(before, after)
        after['facts']['grounds'][0]['document_ids'] = [20]
        self.blocked('EVENT_SNAPSHOT_REMOVED_PREVIOUS_DOCUMENTS',
                     lambda: require_event_snapshot_extension(before, after))

    def test_cumulative_event_cannot_be_removed_by_later_status_snapshot(self):
        before = record(events=(violation(),)).data
        after = record(2, 1, kind='status_event').data
        self.blocked('EVENT_SNAPSHOT_REMOVED_PREVIOUS_EVENTS',
                     lambda: require_event_snapshot_extension(before, after))

    def test_repeated_complete_snapshot_deduplicates_event_proof(self):
        first = record(events=(violation(),))
        later = record(2, 1, kind='status_event', events=(violation(),))
        result = select_claim_context(income_month=date(2026, 11, 1), approved=(first, later))
        self.assertEqual(len(result['lifecycle_events']), 1)

    def test_reused_event_document_cannot_change_occurrence_date(self):
        first = record(events=(violation(),))
        later = record(2, 1, kind='change', events=(violation('2026-11-12'),))
        self.blocked('CONFLICTING_LIFECYCLE_EVENT_DOCUMENT', lambda: select_claim_context(
            income_month=date(2026, 11, 1), approved=(first, later)))

    def test_future_unsupported_restoration_does_not_disable_prior_month(self):
        first = record()
        withdrawal = record(2, 1, receipt=date(2026, 12, 3), kind='restoration_evidence')
        self.assertEqual(select_claim_context(income_month=date(2026, 11, 1), approved=(first, withdrawal))['entitlement_claim_id'], 1)
        self.blocked('UNIMPLEMENTED_PSP_LIFECYCLE_BRANCH', lambda: select_claim_context(
            income_month=date(2026, 12, 1), approved=(first, withdrawal)))


if __name__ == '__main__':
    unittest.main()

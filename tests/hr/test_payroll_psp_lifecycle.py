"""Scratch lifecycle candidates. No PostgreSQL or current repo changes."""
from dataclasses import replace
from datetime import date
from decimal import Decimal as D
from types import SimpleNamespace
import unittest

from test_payroll_psp_claim_selection import record, violation
from test_payroll_psp_resolver import claim, document, resolve, C, K, E, Event, Ground
from app.services.payroll_psp_claim_selection import select_claim_context, require_event_snapshot_extension
from app.services.payroll_psp_proof import reviewed_withdrawal_effective_month
from app.schemas.payroll_psp import PSPClaimCreate
from app.services.payroll_psp_resolver import PSPBlocked


def withdrawal(*, effective=date(2026, 10, 1), approved=True):
    result = record(2, 1, receipt=date(2026, 9, 5), application=date(2026, 9, 5),
                    kind='withdrawal', approved=approved)
    result.data['facts'].update(application_document_id=20, employer_elected=False)
    return replace(result, withdrawal_effective_month=effective)


class LifecycleTests(unittest.TestCase):
    def blocked(self, code, function):
        with self.assertRaises(PSPBlocked) as caught:
            function()
        self.assertEqual(caught.exception.code, code)

    def test_explicit_future_withdrawal_preserves_previous_month(self):
        records = (record(), withdrawal())
        prior = select_claim_context(income_month=date(2026, 9, 1), approved=records)
        after = select_claim_context(income_month=date(2026, 10, 1), approved=records)
        self.assertEqual(prior['entitlement_claim_id'], 1)
        self.assertEqual(after['entitlement_claim_id'], 2)
        self.assertEqual(after['schema'], 'psp-approved-claim-context-v2')
        self.assertEqual(after['contributing_claims'][0]['withdrawal_effective_month'], '2026-10-01')

    def test_existing_context_without_withdrawal_remains_exact_v1_shape(self):
        context = select_claim_context(income_month=date(2026, 9, 1), approved=(record(),))
        self.assertEqual(context['schema'], 'psp-approved-claim-context-v1')
        self.assertNotIn('withdrawal_effective_month', context['approved_lineage'][0])

    def test_pending_future_withdrawal_does_not_disable_before_explicit_month(self):
        self.assertEqual(select_claim_context(income_month=date(2026, 9, 1), approved=(record(),),
            pending=(withdrawal(approved=False),))['entitlement_claim_id'], 1)
        self.blocked('PENDING_PSP_FACTS_REQUIRE_INDEPENDENT_REVIEW', lambda: select_claim_context(
            income_month=date(2026, 10, 1), approved=(record(),), pending=(withdrawal(approved=False),)))

    def test_withdrawal_must_not_reuse_the_original_application_or_change_grounds(self):
        original, candidate = record(), withdrawal()
        candidate.data['facts']['application_document_id'] = 10
        self.blocked('WITHDRAWAL_CHANGED_FACTS_OR_REUSED_APPLICATION',
            lambda: require_event_snapshot_extension(original.data, candidate.data))

    def test_new_genuine_application_can_end_voluntary_withdrawal(self):
        new = record(3, 2, receipt=date(2026, 11, 5), application=date(2026, 11, 5), kind='change')
        new.data['facts']['application_document_id'] = 30
        result = select_claim_context(income_month=date(2026, 11, 1),
            approved=(record(), withdrawal(), new))
        self.assertEqual(result['entitlement_claim_id'], 3)

    def test_withdrawal_statement_cannot_be_reused_as_reinstatement_application(self):
        stopped = withdrawal()
        new = record(3, 2, receipt=date(2026, 9, 5), application=date(2026, 9, 5), kind='change')
        new.data['facts']['application_document_id'] = 20
        self.blocked('CHANGED_ENTITLEMENT_REQUIRES_NEW_APPLICATION', lambda: select_claim_context(
            income_month=date(2026, 10, 1), approved=(record(), stopped, new)))

    def test_new_grounds_require_new_statement_even_when_supporting_documents_are_old(self):
        original, changed = record(), record(2, 1, kind='change')
        changed.data['facts']['grounds'] = [dict(category='highest_awards', status='hero_ukraine', document_ids=[50])]
        self.blocked('CHANGED_ENTITLEMENT_REQUIRES_NEW_APPLICATION',
                     lambda: require_event_snapshot_extension(original.data, changed.data))

    def test_post_withdrawal_event_snapshot_does_not_backdate_withdrawal(self):
        stopped = withdrawal()
        later = replace(stopped, id=3, revision=3, supersedes_id=2, event_kind='status_event',
                        received_on=date(2026, 9, 10), withdrawal_effective_month=None,
                        data=dict(stopped.data, event_kind='status_event'))
        self.assertEqual(select_claim_context(income_month=date(2026, 9, 1),
            approved=(record(), stopped, later))['entitlement_claim_id'], 1)

    def test_cannot_infer_withdrawal_month_or_accept_retroactive_voluntary_statement(self):
        for effective in (None, date(2026, 8, 1), date(2026, 10, 2)):
            self.blocked('EXPLICIT_PROSPECTIVE_WITHDRAWAL_MONTH_REQUIRED', lambda: select_claim_context(
                income_month=date(2026, 10, 1), approved=(record(), withdrawal(effective=effective))))

    def test_native_statement_requires_exact_new_document_and_explicit_month(self):
        data = PSPClaimCreate(request_key='SYNTHETIC', supersedes_id=1, received_on='2026-09-05',
            event_kind='withdrawal', facts=dict(application_document_id=20, employer_elected=False,
                grounds=[dict(category='base')], prohibited_simultaneous_budget_income=False))
        doc = SimpleNamespace(id=20, document_kind='application', subject_key='employee',
            received_on=date(2026, 9, 5), valid_from=date(2026, 10, 1), valid_to=None)
        self.assertEqual(reviewed_withdrawal_effective_month(data, [doc]), date(2026, 10, 1))
        doc.valid_from = None
        self.blocked('EXPLICIT_PROSPECTIVE_WITHDRAWAL_MONTH_REQUIRED',
                     lambda: reviewed_withdrawal_effective_month(data, [doc]))

    def test_new_category_start_and_new_proof_can_reestablish_status_after_previous_loss(self):
        newproof = document(K.ADULT_PENSION, issued=date(2026, 11, 1), received=date(2026, 11, 5),
                            valid_from=date(2026, 11, 1), valid_to=date(2027, 10, 31))
        entry = claim(C.DISABILITY, grounds=(Ground(C.DISABILITY, 'group_ii', (newproof,),
            began_on=date(2026, 11, 1)),),
            events=(Event(E.STATUS_LOST, date(2026, 9, 20), category=C.DISABILITY, proof_id='SYNTHETIC loss'),))
        self.assertEqual(resolve(entry, month=date(2026, 11, 1)).applied, D('2496'))

    def test_changed_status_start_without_new_applicable_proof_is_blocked(self):
        entry = claim(C.DISABILITY)
        entry = replace(entry, grounds=(replace(entry.grounds[0], began_on=date(2026, 11, 1)),),
            events=(Event(E.STATUS_LOST, date(2026, 9, 20), category=C.DISABILITY, proof_id='SYNTHETIC loss'),))
        self.blocked('STATUS_REACQUISITION_DOCUMENT_REQUIRED', lambda: resolve(entry, month=date(2026, 11, 1)))

    def test_new_status_does_not_reset_tax_violation(self):
        entry = claim(C.DISABILITY, events=(Event(E.VIOLATION, date(2026, 8, 20), proof_id='SYNTHETIC violation'),))
        self.assertEqual(resolve(entry).reason, 'RIGHT_SUSPENDED_BY_169_2_4')

    def test_same_day_loss_and_reacquisition_requires_explicit_reviewed_ordering(self):
        newproof = document(K.ADULT_PENSION, valid_from=date(2026, 9, 20))
        entry = claim(C.DISABILITY, grounds=(Ground(C.DISABILITY, 'group_ii', (newproof,),
            began_on=date(2026, 9, 20)),), events=(Event(E.STATUS_LOST, date(2026, 9, 20),
            category=C.DISABILITY, proof_id='SYNTHETIC loss'),))
        self.blocked('SAME_DAY_STATUS_LOSS_AND_REACQUISITION_UNRESOLVED', lambda: resolve(entry))


if __name__ == '__main__':
    unittest.main()

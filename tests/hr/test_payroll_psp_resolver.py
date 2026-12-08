"""Pure acceptance candidates from retained PCU169/Order1227; no DB or repo writes.

Document fixtures are explicitly synthetic verified-adapter inputs. They do not
claim that a real employee filed an application or that a norm was approved.
"""
import unittest
from dataclasses import replace
from datetime import date
from decimal import Decimal as D

from app.services.payroll_psp_resolver import (
    Category as C, DocumentKind as K, EventKind as E, IncomeKind as I,
    VerifiedDocument as Document, VerifiedGround as Ground, VerifiedChild as Child,
    VerifiedClaim as Claim, VerifiedIncome as Income, VerifiedEvent as Event,
    PSPBlocked, NORMATIVE_2026, resolve_psp_entitlement,
)

MONTH = date(2026, 9, 1)


def document(kind, *, subject='employee', received=date(2026, 1, 1), issued=None,
             valid_from=None, valid_to=None, suffix=''):
    return Document('SYNTHETIC:' + kind.value + ':' + subject + suffix, kind,
        issued or date(2025, 12, 1), received, subject, valid_from, valid_to)


def child(key, *, disabled=False, born=date(2016, 4, 3), relationship='parent'):
    documents = [document(K.BIRTH_OR_PARENTAGE, subject=key)]
    if relationship in {'guardian', 'trustee'}:
        documents.append(document(K.GUARDIANSHIP, subject=key))
    if disabled:
        kind = K.CHILD_MEDICAL if born.year > 2010 else K.CHILD_PENSION
        documents.append(document(kind, subject=key))
    return Child(key, born, relationship, True, disabled, tuple(documents))


SIMPLE = {
    C.CHORNOBYL: ('category_2', (K.CHORNOBYL,)),
    C.STUDENT: ('student_no_budget_scholarship', (K.STUDENT,)),
    C.DISABILITY: ('group_ii', (K.ADULT_PENSION,)),
    C.HUMAN_RIGHTS: ('presidential_lifelong_human_rights_scholarship', (K.PRESIDENT_ACT,)),
    C.COMBAT_ABROAD: ('combat_abroad_after_wwii_law3551', (K.COMBAT,)),
    C.HIGHEST_AWARDS: ('hero_ukraine', (K.AWARD,)),
    C.WWII_OR_DISABLED_COMBAT: ('wwii_rear', (K.WWII_REAR,)),
    C.PERSECUTION: ('rehabilitated', (K.PERSECUTION,)),
    C.FORCED_REMOVAL: ('wwii_ussr_forced_removal_qualified_destination', (K.REMOVAL,)),
    C.BLOCKADE: ('leningrad_19410908_19440127', (K.BLOCKADE,)),
}


def claim(category=C.BASE, *, children=(), **kwargs):
    if category in SIMPLE:
        status, kinds = SIMPLE[category]
        ground = Ground(category, status, tuple(document(kind) for kind in kinds))
    elif category == C.SINGLE_PARENT:
        ground = Ground(category, 'single_mother', (document(K.PASSPORT),), not_in_registered_marriage=True)
    else:
        ground = Ground(category)
    result = Claim(1, 2, 'SYNTHETIC:CLAIM', date(2026, 1, 1), document(K.APPLICATION),
                   True, (ground,), tuple(children))
    return replace(result, **kwargs)


def resolve(verified_claim=None, *, amount='3000.00', month=MONTH, incomes=None, **kwargs):
    if incomes is None:
        incomes = (Income('SYNTHETIC:SALARY', 1, 2, month, D(amount)),)
    return resolve_psp_entitlement(income_month=month, company_id=1, employee_id=2,
                                  claim=verified_claim, incomes=incomes, **kwargs)


class MatrixTests(unittest.TestCase):
    def blocked(self, code, function):
        with self.assertRaises(PSPBlocked) as caught:
            function()
        self.assertEqual(caught.exception.code, code)

    def test_exact_14_category_matrix_with_documents(self):
        expected = {
            C.BASE: D('1664'), C.CHILDREN: D('3328'), C.SINGLE_PARENT: D('4992'),
            C.DISABLED_CHILD: D('2496'), C.CHORNOBYL: D('2496'), C.STUDENT: D('2496'),
            C.DISABILITY: D('2496'), C.HUMAN_RIGHTS: D('2496'), C.COMBAT_ABROAD: D('2496'),
            C.HIGHEST_AWARDS: D('3328'), C.WWII_OR_DISABLED_COMBAT: D('3328'),
            C.PERSECUTION: D('3328'), C.FORCED_REMOVAL: D('3328'), C.BLOCKADE: D('3328'),
        }
        self.assertEqual(set(expected), set(C))
        for category, entitlement in expected.items():
            with self.subTest(category=category):
                children = (child('a'), child('b', disabled=True))
                result = resolve(claim(category, children=children), amount='4000.00')
                self.assertEqual(result.lawful_entitlement, entitlement)
                self.assertEqual(result.applied, min(D('4000'), entitlement))
                self.assertEqual(result.selected_key, category.value)
                self.assertEqual(result.normative_status, 'VERIFIED_CANDIDATE')

    def test_required_document_negative_for_all_14_categories(self):
        for category in C:
            with self.subTest(category=category):
                entry = claim(category, children=(child('a'), child('b', disabled=True)))
                if category == C.BASE:
                    entry = replace(entry, application=document(K.PASSPORT))
                elif category in {C.CHILDREN, C.DISABLED_CHILD}:
                    entry = replace(entry, children=tuple(replace(x, documents=()) for x in entry.children))
                else:
                    entry = replace(entry, grounds=(replace(entry.grounds[0], documents=()),))
                self.blocked('MISSING_REQUIRED_DOCUMENT', lambda: resolve(entry))

    def test_statutory_year_parameters_derive_from_pm(self):
        self.assertEqual(NORMATIVE_2026.base, D('1664.00'))
        self.assertEqual(NORMATIVE_2026.limit, D('4660.00'))

    def test_future_medical_renewal_does_not_invalidate_prior_month(self):
        old = document(K.ADULT_PENSION, valid_from=date(2026, 1, 1),
                       valid_to=date(2026, 10, 31), suffix=':old')
        renewal = document(K.ADULT_PENSION, issued=date(2026, 11, 1),
                           received=date(2026, 11, 5), valid_from=date(2026, 11, 1),
                           valid_to=date(2027, 10, 31), suffix=':renewal')
        entry = claim(C.DISABILITY, grounds=(Ground(C.DISABILITY, 'group_ii', (old, renewal)),))
        september = resolve(entry, month=date(2026, 9, 1))
        november = resolve(entry, month=date(2026, 11, 1))
        self.assertEqual(september.applied, D('2496'))
        self.assertEqual(november.applied, D('2496'))
        self.assertEqual(september.candidates[0].document_ids, (old.id,))
        self.assertEqual(november.candidates[0].document_ids, (renewal.id,))

    def test_renewal_received_december_does_not_fabricate_november_proof(self):
        old = document(K.ADULT_PENSION, valid_to=date(2026, 10, 31), suffix=':old')
        renewal = document(K.ADULT_PENSION, issued=date(2026, 11, 1),
                           received=date(2026, 12, 5), valid_from=date(2026, 11, 1),
                           valid_to=date(2027, 10, 31), suffix=':renewal')
        entry = claim(C.DISABILITY, grounds=(Ground(C.DISABILITY, 'group_ii', (old, renewal)),))
        self.assertEqual(resolve(entry, month=date(2026, 9, 1)).applied, D('2496'))
        self.blocked('DOCUMENT_REVIEW_OR_STATUS_EVENT_REQUIRED',
                     lambda: resolve(entry, month=date(2026, 11, 1)))
        self.assertEqual(resolve(entry, month=date(2026, 12, 1)).applied, D('2496'))

    def test_exact_income_limit_and_one_cent_above(self):
        self.assertEqual(resolve(claim(), amount='4660.00').applied, D('1664.00'))
        above = resolve(claim(), amount='4660.01')
        self.assertEqual(above.applied, D('0'))
        self.assertEqual(above.candidates[0].reason, 'INCOME_ABOVE_LIMIT')

    def test_benefit_capped_by_income_and_no_negative_base(self):
        self.assertEqual(resolve(claim(C.HIGHEST_AWARDS), amount='100.00').applied, D('100'))
        zero = resolve(claim(), amount='0.00')
        self.assertEqual(zero.applied, D('0'))
        self.assertEqual(zero.reason, 'ZERO_ELIGIBLE_WAGE')

    def test_children_exception_does_not_double_count_disabled_child(self):
        entry = claim(C.CHILDREN, children=(child('a'), child('b', disabled=True)),
            grounds=(Ground(C.CHILDREN), Ground(C.DISABLED_CHILD)),
            threshold_multiplier_elected=True, other_parent_not_using_multiplier=True)
        result = resolve(entry, amount='9000.00')
        self.assertEqual(result.selected_key, 'children_combined')
        self.assertEqual(result.lawful_entitlement, D('4160.00'))
        self.assertEqual(result.income_limit, D('9320.00'))
        self.assertNotEqual(result.lawful_entitlement, D('5824.00'))

    def test_all_disabled_children_count_once(self):
        entry = claim(C.CHILDREN, children=(child('a', disabled=True), child('b', disabled=True)),
            grounds=(Ground(C.CHILDREN), Ground(C.DISABLED_CHILD)))
        result = resolve(entry, amount='4000.00')
        self.assertEqual(result.lawful_entitlement, D('4992.00'))

    def test_no_threshold_multiplication_for_other_parent(self):
        entry = claim(C.CHILDREN, children=(child('a'), child('b')))
        self.assertEqual(resolve(entry, amount='4660.00').lawful_entitlement, D('3328'))
        self.assertEqual(resolve(entry, amount='4660.01').applied, D('0'))

    def test_unknown_other_parent_statement_does_not_grant_multiplier(self):
        for assertion in (None, False):
            entry = claim(C.CHILDREN, children=(child('a'), child('b')),
                threshold_multiplier_elected=True, other_parent_not_using_multiplier=assertion)
            self.blocked('CHILD_THRESHOLD_ELECTION_NOT_PROVEN', lambda: resolve(entry))

    def test_highest_single_ground_does_not_sum_other_benefits(self):
        grounds = (claim(C.STUDENT).grounds[0], claim(C.HIGHEST_AWARDS).grounds[0], Ground(C.BASE))
        result = resolve(claim(grounds=grounds), amount='4000.00')
        self.assertEqual(result.selected_key, C.HIGHEST_AWARDS.value)
        self.assertEqual(result.applied, D('3328'))

    def test_highest_ground_must_meet_its_income_test(self):
        entry = claim(C.CHILDREN, children=(child('a'), child('b')),
            grounds=(Ground(C.CHILDREN), claim(C.HIGHEST_AWARDS).grounds[0]),
            threshold_multiplier_elected=True, other_parent_not_using_multiplier=True)
        result = resolve(entry, amount='8000.00')
        self.assertEqual(result.selected_key, C.CHILDREN.value)
        self.assertEqual(result.applied, D('3328'))

    def test_generic_enhanced_benefit_does_not_multiply_threshold(self):
        for category in (C.DISABILITY, C.HIGHEST_AWARDS):
            self.assertEqual(resolve(claim(category), amount='5000.00').applied, D('0'))

    def test_midmonth_application_grants_full_monthly_entitlement(self):
        day = date(2026, 9, 27)
        entry = claim(received_on=day, application=document(K.APPLICATION, received=day, issued=day))
        self.assertEqual(resolve(entry).applied, D('1664'))

    def test_issue_date_does_not_substitute_for_received_date(self):
        day = date(2026, 10, 1)
        entry = claim(received_on=day, application=document(K.APPLICATION, received=day,
                                                           issued=date(2026, 8, 1)))
        self.assertEqual(resolve(entry).reason, 'APPLICATION_NOT_RECEIVED_IN_MONTH')

    def test_required_attachment_received_next_month_does_not_grant_current_month(self):
        entry = claim(C.STUDENT, grounds=(Ground(C.STUDENT, 'student_no_budget_scholarship',
            (document(K.STUDENT, received=date(2026, 10, 2)),)),))
        result = resolve(entry)
        self.assertEqual(result.applied, D('0'))
        self.assertEqual(result.candidates[0].reason, 'REQUIRED_DOCUMENTS_NOT_RECEIVED')

    def test_application_does_not_expire_at_calendar_year_boundary(self):
        entry = claim(received_on=date(2025, 6, 2),
            application=document(K.APPLICATION, received=date(2025, 6, 2), issued=date(2025, 6, 2)))
        self.assertEqual(resolve(entry).applied, D('1664'))

    def test_no_application_or_no_employer_election(self):
        self.assertEqual(resolve(None).reason, 'NO_APPLICATION')
        self.assertEqual(resolve(claim(employer_elected=False)).reason, 'EMPLOYER_NOT_ELECTED')

    def test_all_employee_contracts_aggregate_once(self):
        incomes = (Income('SYNTHETIC:primary', 1, 2, MONTH, D('2000')),
                   Income('SYNTHETIC:internal_secondary', 1, 2, MONTH, D('2000')))
        self.assertEqual(resolve(claim(), incomes=incomes).applied, D('1664'))
        excessive = incomes + (Income('SYNTHETIC:successive_primary', 1, 2, MONTH, D('700')),)
        self.assertEqual(resolve(claim(), incomes=excessive).applied, D('0'))

    def test_external_secondary_elected_employer_not_rejected(self):
        incomes = (Income('SYNTHETIC:external_secondary', 1, 2, MONTH, D('3000')),)
        self.assertEqual(resolve(claim(), incomes=incomes).applied, D('1664'))

    def test_salary_leave_sick_aggregate_income_month_not_payment_date(self):
        incomes = (Income('salary', 1, 2, MONTH, D('1000')),
                   Income('leave', 1, 2, MONTH, D('1000'), I.LEAVE),
                   Income('sick', 1, 2, MONTH, D('1000'), I.SICK),
                   Income('next_month_leave', 1, 2, date(2026, 10, 1), D('9000'), I.LEAVE))
        result = resolve(claim(), incomes=incomes)
        self.assertEqual(result.eligible_wage, D('3000'))
        self.assertEqual(result.income_source_ids, ('leave', 'salary', 'sick'))

    def test_nonwage_income_excluded_and_fop_status_not_employee_prohibition(self):
        incomes = (Income('salary', 1, 2, MONTH, D('3000')),
                   Income('business', 1, 2, MONTH, D('500000'), I.BUSINESS),
                   Income('severance', 1, 2, MONTH, D('20000'), I.SEVERANCE))
        result = resolve(claim(), incomes=incomes)
        self.assertEqual(result.applied, D('1664'))
        self.assertEqual(result.eligible_wage, D('3000'))

    def test_simultaneous_budget_stipend_blocks_salary_psp(self):
        self.assertEqual(resolve(claim(C.STUDENT, prohibited_simultaneous_budget_income=True)).applied, D('0'))
        self.blocked('SIMULTANEOUS_BUDGET_INCOME_STATUS_UNKNOWN',
            lambda: resolve(claim(prohibited_simultaneous_budget_income=None)))

    def test_group_iii_and_generic_ubd_not_enhanced_category(self):
        for category, status in ((C.DISABILITY, 'group_iii'), (C.COMBAT_ABROAD, 'ato_oos_ubd')):
            entry = claim(category)
            entry = replace(entry, grounds=(replace(entry.grounds[0], status=status),))
            self.assertEqual(resolve(entry).applied, D('0'))

    def test_child_turns18_keeps_right_through_year(self):
        children = (child('a', born=date(2008, 2, 1)), child('b'))
        self.assertEqual(resolve(claim(C.CHILDREN, children=children)).lawful_entitlement, D('3328'))
        too_old = replace(children[0], born_on=date(2007, 12, 31))
        self.assertEqual(resolve(claim(C.CHILDREN, children=(too_old, children[1]))).applied, D('0'))

    def test_child18_medical_proof_covering_birthday_not_silently_discarded(self):
        birthday = date(2026, 2, 1)
        kid = child('a', disabled=True, born=date(2008, 2, 1))
        kid = replace(kid, documents=(kid.documents[0],
            replace(kid.documents[1], valid_from=date(2025, 1, 1), valid_to=birthday, valid_to_reason='age18')))
        self.assertEqual(resolve(claim(C.DISABLED_CHILD, children=(kid,))).applied, D('2496'))
        kid = replace(kid, documents=(kid.documents[0], replace(kid.documents[1], valid_to_reason=None)))
        self.blocked('DOCUMENT_REVIEW_OR_STATUS_EVENT_REQUIRED',
                     lambda: resolve(claim(C.DISABLED_CHILD, children=(kid,))))

    def test_child_death_keeps_right_only_through_death_year(self):
        for day, expected in ((date(2026, 3, 5), D('3328')), (date(2025, 3, 5), D('0'))):
            entry = claim(C.CHILDREN, children=(child('a'), child('b')),
                events=(Event(E.CHILD_DEATH, day, 'a', proof_id='SYNTHETIC:death'),))
            self.assertEqual(resolve(entry).lawful_entitlement, expected)

    def test_parent_rights_or_state_maintenance_stop_same_month(self):
        for event_kind in (E.PARENT_RIGHTS_LOST, E.CHILD_STATE_MAINTENANCE, E.CHILD_CADET_STATE_MAINTENANCE):
            entry = claim(C.CHILDREN, children=(child('a'), child('b')),
                events=(Event(event_kind, date(2026, 9, 29), 'a', proof_id='SYNTHETIC:event'),))
            self.assertEqual(resolve(entry).applied, D('0'))

    def test_other_status_loss_applies_from_next_month(self):
        entry = claim(C.DISABILITY, events=(Event(E.STATUS_LOST, date(2026, 9, 2),
            category=C.DISABILITY, proof_id='SYNTHETIC:loss'),))
        self.assertEqual(resolve(entry).applied, D('2496'))
        self.assertEqual(resolve(entry, month=date(2026, 10, 1)).applied, D('0'))

    def test_last_employee_month_retains_right(self):
        for kind in (E.TERMINATION, E.EMPLOYEE_DEATH, E.RESIDENCY_LOST):
            entry = claim(events=(Event(kind, date(2026, 9, 2), proof_id='SYNTHETIC:last'),))
            self.assertEqual(resolve(entry).applied, D('1664'))
            self.assertEqual(resolve(entry, month=date(2026, 10, 1)).applied, D('0'))

    def test_unresolved_remarriage_child_disability_end_and_medical_types_block(self):
        kid = child('a', disabled=True)
        entry = claim(C.SINGLE_PARENT, children=(kid,),
            events=(Event(E.REMARRIAGE, date(2026, 9, 2), proof_id='SYNTHETIC:marriage'),))
        self.blocked('UNCLASSIFIED_REMARRIAGE_CESSATION_MONTH', lambda: resolve(entry))
        entry = claim(C.DISABLED_CHILD, children=(kid,),
            events=(Event(E.CHILD_DISABILITY_ENDED, date(2026, 9, 2), 'a', proof_id='SYNTHETIC:end'),))
        self.blocked('UNCLASSIFIED_CHILD_DISABILITY_END_MONTH', lambda: resolve(entry))
        entry = claim(C.DISABILITY, grounds=(Ground(C.DISABILITY, 'group_ii', (document(K.EXPERT_TEAM),)),))
        self.blocked('UNVERIFIED_PSP_MEDICAL_DOCUMENT_TYPE', lambda: resolve(entry))

    def test_widow_requires_both_actual_marriage_and_spouse_death_documents(self):
        docs = (document(K.PASSPORT), document(K.MARRIAGE), document(K.SPOUSE_DEATH))
        entry = claim(C.SINGLE_PARENT, children=(child('a'),),
            grounds=(Ground(C.SINGLE_PARENT, 'widow', docs, not_in_registered_marriage=True),))
        self.assertEqual(resolve(entry).applied, D('2496'))
        entry = replace(entry, grounds=(replace(entry.grounds[0], documents=docs[:-1]),))
        self.blocked('MISSING_REQUIRED_DOCUMENT', lambda: resolve(entry))

    def test_guardian_requires_actual_guardianship_document(self):
        kid = child('a', relationship='guardian')
        entry = claim(C.SINGLE_PARENT, children=(kid,),
            grounds=(Ground(C.SINGLE_PARENT, 'guardian', (document(K.PASSPORT),), not_in_registered_marriage=True),))
        self.assertEqual(resolve(entry).applied, D('2496'))
        entry = replace(entry, children=(replace(kid, documents=kid.documents[:1]),))
        self.blocked('MISSING_REQUIRED_DOCUMENT', lambda: resolve(entry))

    def test_violation_suspension_and_next_month_restoration_from_verified_financial_fact(self):
        entry = claim(events=(Event(E.VIOLATION, date(2026, 8, 2), proof_id='SYNTHETIC:violation'),))
        self.assertEqual(resolve(entry).reason, 'RIGHT_SUSPENDED_BY_169_2_4')
        entry = replace(entry, verified_full_violation_repayment_on=date(2026, 9, 2),
                        full_repayment_proof_id='SYNTHETIC:all_underpayment_and_penalty_settled')
        self.assertEqual(resolve(entry).reason, 'RESTORATION_STARTS_MONTH_AFTER_FULL_REPAYMENT')
        self.assertEqual(resolve(entry, month=date(2026, 10, 1)).applied, D('1664'))

    def test_repayment_date_without_native_proof_does_not_restore(self):
        entry = claim(events=(Event(E.VIOLATION, date(2026, 8, 2), proof_id='SYNTHETIC:violation'),),
            verified_full_violation_repayment_on=date(2026, 8, 30))
        self.blocked('INVALID_FULL_REPAYMENT_PROOF', lambda: resolve(entry))

    def test_expired_document_is_not_implicit_loss_event(self):
        entry = claim(C.DISABILITY, grounds=(Ground(C.DISABILITY, 'group_ii',
            (document(K.ADULT_PENSION, valid_to=date(2026, 8, 31)),)),))
        self.blocked('DOCUMENT_REVIEW_OR_STATUS_EVENT_REQUIRED', lambda: resolve(entry))

    def test_unsupported_historical_edition_or_arbitrary_year_values_block(self):
        self.blocked('UNSUPPORTED_NORMATIVE_EDITION_OR_YEAR',
            lambda: resolve(claim(), month=date(2024, 9, 1)))
        self.blocked('UNSUPPORTED_NORMATIVE_EDITION_OR_YEAR',
            lambda: resolve(claim(), normative=replace(NORMATIVE_2026, living_minimum=D('5000'))))

    def test_signed_reviewed_income_adjustment_uses_actual_monthly_net(self):
        incomes = (Income('salary', 1, 2, MONTH, D('5000')),
            Income('adjustment', 1, 2, MONTH, D('-500'), reviewed_adjustment=True))
        self.assertEqual(resolve(claim(), incomes=incomes).applied, D('1664'))
        self.blocked('UNREVIEWED_NEGATIVE_INCOME', lambda: resolve(claim(),
            incomes=(incomes[0], replace(incomes[1], reviewed_adjustment=False))))

    def test_duplicate_and_cross_employee_sources_or_claims_block(self):
        row = Income('salary', 1, 2, MONTH, D('3000'))
        self.blocked('DUPLICATED_INCOME_SOURCE', lambda: resolve(claim(), incomes=(row, row)))
        self.blocked('INCOME_OWNERSHIP_MISMATCH',
            lambda: resolve(claim(), incomes=(replace(row, company_id=8),)))
        self.blocked('CLAIM_OWNERSHIP_MISMATCH', lambda: resolve(replace(claim(), employee_id=8)))

    def test_invalid_finite_money_and_unverified_event_block(self):
        self.blocked('INVALID_MONEY', lambda: resolve(claim(), amount='NaN'))
        self.blocked('INVALID_MONEY', lambda: resolve(claim(), amount='100.001'))
        self.blocked('UNVERIFIED_LIFECYCLE_EVENT', lambda: resolve(claim(
            events=(Event(E.VIOLATION, MONTH),))))

    def test_no_actual_document_number_is_required_for_synthetic_free_form_application(self):
        self.assertFalse(hasattr(claim().application, 'document_number'))
        self.assertEqual(resolve(claim()).applied, D('1664'))

    def test_civil_service_requires_separate_application_exception_policy(self):
        self.blocked('UNSUPPORTED_EMPLOYMENT_REGIME', lambda: resolve(claim(), regime='civil_service'))

    def test_same_document_id_cannot_describe_two_different_children(self):
        first, second = child('a'), child('b')
        second = replace(second, documents=(replace(second.documents[0], id=first.documents[0].id),))
        self.blocked('INCONSISTENT_DOCUMENT_SNAPSHOT',
            lambda: resolve(claim(C.CHILDREN, children=(first, second))))

    def test_single_guardian_or_parent_requires_marital_fact(self):
        entry = claim(C.SINGLE_PARENT, children=(child('a'),))
        entry = replace(entry, grounds=(replace(entry.grounds[0], not_in_registered_marriage=None),))
        self.blocked('MARITAL_STATUS_FACT_REQUIRED', lambda: resolve(entry))
        entry = replace(entry, grounds=(replace(entry.grounds[0], not_in_registered_marriage=False),))
        self.assertEqual(resolve(entry).applied, D('0'))

    def test_persecution_evidence_must_match_exact_subcategory(self):
        entry = claim(C.PERSECUTION, grounds=(Ground(C.PERSECUTION, 'rehabilitated',
            (document(K.NAZI_VICTIM),)),))
        self.blocked('MISSING_REQUIRED_DOCUMENT', lambda: resolve(entry))


if __name__ == '__main__':
    unittest.main()

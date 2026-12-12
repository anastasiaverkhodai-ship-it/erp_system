"""Synthetic child-document scenarios. No employee, legal signoff or real evidence."""
from dataclasses import replace
from datetime import date
from decimal import Decimal as D

import pytest

from test_payroll_psp_resolver import C, E, K, Event, Ground, MONTH, PSPBlocked, child, claim, document, resolve

BIRTHDAY = date(2026, 9, 16)
END = date(2026, 9, 30)
KEY = 'synthetic-child'


def transition_child():
    base = child(KEY, born=date(2010, 9, 16))
    early = document(K.CHILD_MEDICAL, subject=KEY, valid_from=date(2026, 1, 1), valid_to=BIRTHDAY)
    late = document(K.CHILD_PENSION, subject=KEY, issued=BIRTHDAY, received=BIRTHDAY,
                    valid_from=BIRTHDAY, valid_to=date(2027, 9, 15))
    return replace(base, disabled=True, documents=(*base.documents, early, late))


def test_transition_selects_both_proofs_once_only_during_birthday_month():
    person = transition_child()
    birth, early, late = person.documents
    extra = replace(late, id=late.id + ':later')
    proof = claim(C.DISABLED_CHILD, children=(replace(person, documents=(extra, late, early, birth)),))
    for month, documents in [(date(2026, 8, 1), (birth, early)), (MONTH, (birth, early, late)),
                             (date(2026, 10, 1), (birth, late))]:
        outcome = resolve(proof, month=month)
        assert outcome.applied == outcome.lawful_entitlement == D('2496')
        assert outcome.candidates[0].child_keys == (KEY,)
        assert outcome.candidates[0].document_ids == tuple(sorted(d.id for d in documents))
        assert outcome.normative_status == 'VERIFIED_CANDIDATE'


@pytest.mark.parametrize('which,delta', [
    (1, None), (2, None),
    (1, {'valid_from': None}), (2, {'valid_to': None}),
    (1, {'valid_from': date(2026, 9, 2)}), (1, {'received_on': date(2026, 9, 2)}),
    (1, {'valid_to': date(2026, 9, 15)}), (2, {'valid_from': date(2026, 9, 17)}),
    (2, {'received_on': date(2026, 9, 17)}), (2, {'valid_to': date(2026, 9, 29)}),
    (2, {'kind': K.EXPERT_TEAM}), (2, {'kind': K.ADULT_PENSION}), (2, {'kind': K.CHILD_MSEC}),
])
def test_transition_does_not_infer_dates_or_admissibility(which, delta):
    person = transition_child()
    docs = list(person.documents)
    if delta is None:
        docs.pop(which)
    else:
        docs[which] = replace(docs[which], **delta)
    with pytest.raises(PSPBlocked, match='UNVERIFIED_CHILD_MEDICAL_TRANSITION_MONTH'):
        resolve(claim(C.DISABLED_CHILD, children=(replace(person, documents=tuple(docs)),)))


def test_transition_never_combines_siblings_or_assumes_continuity_after_loss():
    person = transition_child()
    birth, early, late = person.documents
    wrong = replace(person, documents=(birth, early, replace(late, subject_key='sibling')))
    with pytest.raises(PSPBlocked, match='DOCUMENT_SUBJECT_MISMATCH'):
        resolve(claim(C.DISABLED_CHILD, children=(wrong,)))
    ended = Event(E.CHILD_DISABILITY_ENDED, BIRTHDAY, subject_key=KEY, proof_id='SYNTHETIC')
    with pytest.raises(PSPBlocked, match='UNCLASSIFIED_CHILD_DISABILITY_END_MONTH'):
        resolve(claim(C.DISABLED_CHILD, children=(person,), events=(ended,)))


@pytest.mark.parametrize('category,before,after', [
    (C.SINGLE_PARENT, '4992', '2496'), (C.DISABLED_CHILD, '2496', '0'), (C.CHILDREN, '3328', '0'),
])
def test_child_relinquishment_ends_only_affected_child_from_event_month(category, before, after):
    event = Event(E.CHILD_RELINQUISHED, END, subject_key=KEY, proof_id='SYNTHETIC')
    proof = claim(category, children=(child(KEY, disabled=True), child('sibling')), events=(event,))
    assert resolve(proof, month=date(2026, 8, 1)).lawful_entitlement == D(before)
    for month in [MONTH, date(2026, 10, 1)]:
        result = resolve(proof, month=month)
        assert result.lawful_entitlement == D(after)
        assert KEY not in result.candidates[0].child_keys
        if category == C.SINGLE_PARENT:
            assert result.candidates[0].child_keys == ('sibling',)


def test_relinquishment_recomputes_family_threshold_without_erasing_other_children():
    event = Event(E.CHILD_RELINQUISHED, END, subject_key=KEY, proof_id='SYNTHETIC')
    proof = claim(C.CHILDREN, children=(child(KEY, disabled=True), child('b'), child('c')),
                  grounds=(Ground(C.CHILDREN), Ground(C.DISABLED_CHILD)), events=(event,),
                  threshold_multiplier_elected=True, other_parent_not_using_multiplier=True)
    before = resolve(proof, month=date(2026, 8, 1), amount='9400')
    assert before.applied == D('5824') and before.income_limit == D('13980')
    assert resolve(proof, amount='9400').applied == D('0')
    current = resolve(proof, amount='9320')
    assert current.income_limit == D('9320') and current.applied == D('3328')
    assert current.candidates[0].child_keys == ('b', 'c')

"""Pure PSP entitlement candidate for ordinary Ukrainian employment (2026).

NOT an authorization boundary: inputs must be loaded from native independently
reviewed claims/documents and frozen earning sources by the DB adapter. This
module neither authenticates a document nor approves normative/report mappings.
It deliberately does not implement assessment or collection of a 169.2.4 debt.
"""
from __future__ import annotations

from calendar import monthrange
from dataclasses import dataclass
from datetime import date
from decimal import Decimal, ROUND_HALF_UP
from enum import Enum

D = Decimal
ZERO = D('0.00')


class PSPBlocked(ValueError):
    def __init__(self, code: str, detail: str = ''):
        self.code, self.detail = code, detail
        super().__init__(code + (': ' + detail if detail else ''))


class Category(str, Enum):
    BASE = 'base'
    CHILDREN = 'children_two_plus'
    SINGLE_PARENT = 'single_parent_child'
    DISABLED_CHILD = 'disabled_child'
    CHORNOBYL = 'chornobyl_1_2'
    STUDENT = 'student_no_budget_stipend'
    DISABILITY = 'disability_i_ii'
    HUMAN_RIGHTS = 'lifelong_human_rights_scholar'
    COMBAT_ABROAD = 'combat_abroad'
    HIGHEST_AWARDS = 'highest_awards'
    WWII_OR_DISABLED_COMBAT = 'wwii_or_disabled_combat_abroad'
    PERSECUTION = 'nazi_persecution_or_rehabilitated'
    FORCED_REMOVAL = 'forced_removal'
    BLOCKADE = 'leningrad_blockade'


LEGAL = {
    Category.BASE: '169.1.1', Category.CHILDREN: '169.1.2',
    Category.SINGLE_PARENT: '169.1.3(a)', Category.DISABLED_CHILD: '169.1.3(b)',
    Category.CHORNOBYL: '169.1.3(v)', Category.STUDENT: '169.1.3(g)',
    Category.DISABILITY: '169.1.3(g2)', Category.HUMAN_RIGHTS: '169.1.3(d)',
    Category.COMBAT_ABROAD: '169.1.3(e)', Category.HIGHEST_AWARDS: '169.1.4(a)',
    Category.WWII_OR_DISABLED_COMBAT: '169.1.4(b)', Category.PERSECUTION: '169.1.4(v)',
    Category.FORCED_REMOVAL: '169.1.4(g)', Category.BLOCKADE: '169.1.4(g2)',
}
CHILD_CATEGORIES = frozenset({Category.CHILDREN, Category.SINGLE_PARENT, Category.DISABLED_CHILD})
ENHANCED_150 = frozenset({Category.CHORNOBYL, Category.STUDENT, Category.DISABILITY,
                        Category.HUMAN_RIGHTS, Category.COMBAT_ABROAD})
ENHANCED_200 = frozenset({Category.HIGHEST_AWARDS, Category.WWII_OR_DISABLED_COMBAT,
                        Category.PERSECUTION, Category.FORCED_REMOVAL, Category.BLOCKADE})
NEXT_MONTH_LOSS = ENHANCED_150 | ENHANCED_200


class DocumentKind(str, Enum):
    PSP_ACTUAL_WITHHOLDING = 'psp_actual_withholding'
    PSP_COLLECTION_AUTHORITY = 'psp_collection_authority'
    PSP_EMPLOYER_COVERAGE = 'psp_employer_coverage'
    PSP_EMPLOYER_REPAYMENT = 'psp_employer_repayment'
    PSP_PERSONAL_REPAYMENT = 'psp_personal_repayment'
    PSP_ANNUAL_DECLARATION = 'psp_annual_declaration'
    PSP_RECOVERY_REVERSAL = 'psp_recovery_reversal'
    PRIOR_EMPLOYER_PSP = 'previous_employer_psp_at_dismissal'
    APPLICATION = 'application'
    BIRTH_OR_PARENTAGE = 'birth_or_parentage_or_foreign_age'
    GUARDIANSHIP = 'guardianship_order'
    PASSPORT = 'passport'
    MARRIAGE = 'marriage_certificate'
    SPOUSE_DEATH = 'spouse_death_certificate'
    CHILD_MEDICAL = 'child_under16_moh_conclusion'
    CHILD_PENSION = 'child_pension_certificate'
    CHILD_RELINQUISHMENT = 'child_relinquishment_evidence'
    CHILD_MSEC = 'child16_18_msec'
    CHORNOBYL = 'chornobyl_qualified_certificate_or_award'
    STUDENT = 'study_and_no_budget_scholarship_certificate'
    ADULT_PENSION = 'adult_disability_pension_certificate'
    ADULT_MSEC = 'adult_msec'
    EXPERT_TEAM = 'expert_team_extract_unverified_psp_admissibility'
    PRESIDENT_ACT = 'president_human_rights_scholarship_act'
    COMBAT = 'competent_combat_certificate'
    AWARD = 'qualified_award_book_or_competent_certificate'
    WWII_REAR = 'wwii_rear_work_certificate'
    PERSECUTION = 'competent_persecution_or_rehabilitation_certificate'
    NAZI_VICTIM = 'nazi_persecution_victim_certificate'
    REMOVAL = 'competent_forced_removal_certificate'
    BLOCKADE = 'competent_blockade_presence_certificate'


@dataclass(frozen=True)
class VerifiedDocument:
    """The native adapter has already verified ownership, content and review."""
    id: str
    kind: DocumentKind
    issued_on: date
    received_on: date
    subject_key: str = 'employee'
    valid_from: date | None = None
    valid_to: date | None = None
    valid_to_reason: str | None = None  # verified age18 / review_due / status_loss


class EventKind(str, Enum):
    CHILD_DEATH = 'child_death'
    PARENT_RIGHTS_LOST = 'parent_rights_lost'
    CHILD_RELINQUISHED = 'child_relinquished'
    CHILD_STATE_MAINTENANCE = 'child_state_maintenance'
    CHILD_CADET_STATE_MAINTENANCE = 'child_cadet_state_maintenance'
    STATUS_LOST = 'status_lost'
    REMARRIAGE = 'remarriage'
    CHILD_DISABILITY_ENDED = 'child_disability_ended'
    PRIOR_EMPLOYER_PSP = 'previous_employer_psp_applied'
    TERMINATION = 'employment_termination'
    EMPLOYEE_DEATH = 'employee_death'
    RESIDENCY_LOST = 'residency_lost'
    VIOLATION = 'verified_169_2_4_violation'


@dataclass(frozen=True)
class VerifiedEvent:
    kind: EventKind
    occurred_on: date
    subject_key: str = 'employee'
    category: Category | None = None
    proof_id: str = ''


@dataclass(frozen=True)
class VerifiedChild:
    key: str
    born_on: date
    relationship: str = 'parent'  # parent / guardian / trustee
    # Historical qualifying facts: do not set these False just because the
    # child died/reached18; dated events determine statutory year-end retention.
    maintained: bool = True
    disabled: bool = False
    documents: tuple[VerifiedDocument, ...] = ()


@dataclass(frozen=True)
class VerifiedGround:
    category: Category
    # A narrowly classified factual status, not a free-form monetary benefit.
    status: str = ''
    documents: tuple[VerifiedDocument, ...] = ()
    child_keys: tuple[str, ...] = ()
    began_on: date | None = None
    not_in_registered_marriage: bool | None = None


@dataclass(frozen=True)
class VerifiedEmploymentEpisode:
    source_sha256: str
    superseded_termination_dates: tuple[date, ...] = ()
    not_applied_reason: str | None = None


@dataclass(frozen=True)
class VerifiedClaim:
    company_id: int
    employee_id: int
    id: str
    received_on: date
    application: VerifiedDocument
    employer_elected: bool
    grounds: tuple[VerifiedGround, ...]
    children: tuple[VerifiedChild, ...] = ()
    threshold_multiplier_elected: bool = False
    other_parent_not_using_multiplier: bool | None = None
    prohibited_simultaneous_budget_income: bool | None = False
    events: tuple[VerifiedEvent, ...] = ()
    # The DB adapter must prove all assessed 169.2.4 underpayment AND penalty
    # were actually paid; this date alone is not public authorization input.
    verified_full_violation_repayment_on: date | None = None
    full_repayment_proof_id: str | None = None
    employment_episode: VerifiedEmploymentEpisode | None = None


class IncomeKind(str, Enum):
    SALARY = 'salary'
    SICK = 'sick'
    LEAVE = 'leave'
    SEVERANCE = 'severance'
    BUSINESS = 'business'
    OTHER = 'other'


WAGE_KINDS = frozenset({IncomeKind.SALARY, IncomeKind.SICK, IncomeKind.LEAVE})


@dataclass(frozen=True)
class VerifiedIncome:
    id: str
    company_id: int
    employee_id: int
    income_month: date
    amount: Decimal
    kind: IncomeKind = IncomeKind.SALARY
    reviewed_adjustment: bool = False


@dataclass(frozen=True)
class NormativeYear:
    year: int
    living_minimum: Decimal
    version: str
    source_manifest: str
    status: str = 'VERIFIED_CANDIDATE'

    @property
    def base(self) -> Decimal:
        return (self.living_minimum / 2).quantize(D('.01'))

    @property
    def limit(self) -> Decimal:
        return ((self.living_minimum * D('1.4') / 10)
                .quantize(D('1'), rounding=ROUND_HALF_UP) * 10).quantize(D('.01'))


NORMATIVE_2026 = NormativeYear(2026, D('3328.00'), 'ua-pcu169-2026-retained-20261128-v1',
    'docs/normative_evidence/2026_12_07_completion/psp_catalog/normative_policy_manifest.json')


@dataclass(frozen=True)
class Candidate:
    key: str
    categories: tuple[Category, ...]
    entitlement: Decimal
    income_limit: Decimal
    applicable: bool
    reason: str
    child_keys: tuple[str, ...] = ()
    document_ids: tuple[str, ...] = ()


@dataclass(frozen=True)
class PSPDecision:
    income_month: date
    status: str
    reason: str
    eligible_wage: Decimal
    lawful_entitlement: Decimal
    income_limit: Decimal | None
    applied: Decimal
    selected_key: str | None
    candidates: tuple[Candidate, ...]
    normative_version: str
    normative_status: str
    income_source_ids: tuple[str, ...]


def _month(day: date) -> date:
    if type(day) is not date:
        raise PSPBlocked('INVALID_DATE')
    return day.replace(day=1)


def _money(amount: Decimal) -> Decimal:
    if not isinstance(amount, Decimal) or not amount.is_finite() or amount != amount.quantize(D('.01')):
        raise PSPBlocked('INVALID_MONEY')
    return amount


def _documents(docs: tuple[VerifiedDocument, ...], *, subject: str, end: date,
               required: tuple[frozenset[DocumentKind], ...], allow_expired_month=False,
               eighteenth_birthday: date | None = None) -> tuple[bool, tuple[str, ...]]:
    ids = set()
    for doc in docs:
        if not doc.id or doc.id in ids or not isinstance(doc.kind, DocumentKind):
            raise PSPBlocked('INVALID_OR_DUPLICATED_DOCUMENT')
        ids.add(doc.id)
        if doc.subject_key != subject:
            raise PSPBlocked('DOCUMENT_SUBJECT_MISMATCH', doc.id)
        if (type(doc.issued_on) is not date or type(doc.received_on) is not date
                or doc.issued_on > doc.received_on
                or (doc.valid_from is not None and doc.valid_to is not None and doc.valid_from > doc.valid_to)):
            raise PSPBlocked('INVALID_DOCUMENT_DATES', doc.id)
    chosen = []
    for alternatives in required:
        matching = [doc for doc in docs if doc.kind in alternatives]
        if not matching:
            if any(doc.kind == DocumentKind.EXPERT_TEAM for doc in docs) and alternatives & {
                    DocumentKind.ADULT_PENSION, DocumentKind.ADULT_MSEC, DocumentKind.CHILD_PENSION,
                    DocumentKind.CHILD_MSEC, DocumentKind.CHILD_MEDICAL}:
                raise PSPBlocked('UNVERIFIED_PSP_MEDICAL_DOCUMENT_TYPE')
            raise PSPBlocked('MISSING_REQUIRED_DOCUMENT', '|'.join(sorted(kind.value for kind in alternatives)))
        available = [doc for doc in matching if doc.received_on <= end
                     and (doc.valid_from is None or doc.valid_from <= end)]
        if not available:
            return False, ()
        # A document expiry is not evidence that the underlying legal status
        # ended. Permit the loss month only when the caller supplied that event.
        usable = [doc for doc in available if doc.valid_to is None or doc.valid_to >= end
                  or (allow_expired_month and _month(doc.valid_to) == _month(end))
                  or (eighteenth_birthday is not None and eighteenth_birthday.year == end.year
                      and eighteenth_birthday <= end and doc.valid_to >= eighteenth_birthday
                      and doc.valid_to_reason == 'age18'
                      and (doc.valid_from is None or doc.valid_from <= eighteenth_birthday))]
        if not usable:
            raise PSPBlocked('DOCUMENT_REVIEW_OR_STATUS_EVENT_REQUIRED', available[0].id)
        chosen.append(min(usable, key=lambda doc: (doc.received_on, doc.id)).id)
    return True, tuple(sorted(set(chosen)))


def _event_loss(claim: VerifiedClaim, ground: VerifiedGround, month: date) -> tuple[bool, bool]:
    category = ground.category
    loss_this_month = False
    for event in claim.events:
        if event.kind == EventKind.STATUS_LOST and event.category == category:
            if category not in NEXT_MONTH_LOSS:
                raise PSPBlocked('UNCLASSIFIED_STATUS_LOSS_RULE', category.value)
            if ground.began_on is not None:
                if event.occurred_on == ground.began_on:
                    raise PSPBlocked('SAME_DAY_STATUS_LOSS_AND_REACQUISITION_UNRESOLVED')
                if event.occurred_on < ground.began_on:
                    continue  # new documented entitlement, not erased history
            if _month(event.occurred_on) < month:
                return True, False
            loss_this_month |= _month(event.occurred_on) == month
    return False, loss_this_month


def _transition_proof(child: VerifiedChild, month: date, birthday: date, end: date) -> tuple[str, str]:
    """Order 1227 §5(2). No day-count proration or inferred validity.

    Require both age-specific proofs with explicit overlapping coverage on
    the birthday. This is a conservative evidence test, not a statutory
    submission deadline. No extrapolation to a new medical form.
    """
    def covering(kind: DocumentKind, start: date, through: date) -> str:
        eligible = (doc for doc in child.documents if doc.kind == kind
                    and doc.received_on <= start
                    and doc.valid_from is not None and doc.valid_from <= start
                    and doc.valid_to is not None and doc.valid_to >= through)
        chosen = min(eligible, key=lambda doc: (doc.received_on, doc.id), default=None)
        if chosen is None:
            raise PSPBlocked('UNVERIFIED_CHILD_MEDICAL_TRANSITION_MONTH', child.key)
        return chosen.id

    return (covering(DocumentKind.CHILD_MEDICAL, month, birthday),
            covering(DocumentKind.CHILD_PENSION, birthday, end))


def _eligible_children(claim: VerifiedClaim, ground: VerifiedGround, month: date, end: date):
    by_key = {child.key: child for child in claim.children}
    keys = ground.child_keys or tuple(by_key)
    if len(set(keys)) != len(keys) or any(key not in by_key for key in keys):
        raise PSPBlocked('INVALID_CHILD_MEMBERSHIP')
    result = []
    for key in keys:
        child = by_key[key]
        if child.relationship not in {'parent', 'guardian', 'trustee'}:
            raise PSPBlocked('UNCLASSIFIED_CHILD_RELATIONSHIP', key)
        if not child.maintained or child.born_on > end or child.born_on.year + 18 < month.year:
            continue
        if ground.category == Category.DISABLED_CHILD and not child.disabled:
            continue
        removed = False
        for event in claim.events:
            if event.subject_key != key or _month(event.occurred_on) > month:
                continue
            if event.kind == EventKind.CHILD_DEATH and event.occurred_on.year < month.year:
                removed = True
            if event.kind in {EventKind.PARENT_RIGHTS_LOST, EventKind.CHILD_RELINQUISHED,
                              EventKind.CHILD_STATE_MAINTENANCE, EventKind.CHILD_CADET_STATE_MAINTENANCE}:
                removed = True
            if event.kind == EventKind.CHILD_DISABILITY_ENDED and ground.category == Category.DISABLED_CHILD:
                raise PSPBlocked('UNCLASSIFIED_CHILD_DISABILITY_END_MONTH', key)
        if removed:
            continue
        required = [frozenset({DocumentKind.BIRTH_OR_PARENTAGE})]
        if child.relationship in {'guardian', 'trustee'}:
            required.append(frozenset({DocumentKind.GUARDIANSHIP}))
        transition = None
        if ground.category == Category.DISABLED_CHILD:
            sixteenth = child.born_on.replace(year=child.born_on.year + 16)
            if _month(sixteenth) == month and sixteenth.day != 1:
                transition = sixteenth
            else:
                required.append(frozenset({DocumentKind.CHILD_MEDICAL}) if end < sixteenth else
                                frozenset({DocumentKind.CHILD_PENSION, DocumentKind.CHILD_MSEC}))
        birthday18 = date(child.born_on.year + 18, child.born_on.month,
                          min(child.born_on.day, monthrange(child.born_on.year + 18, child.born_on.month)[1]))
        available, ids = _documents(child.documents, subject=key, end=end, required=tuple(required),
                                    eighteenth_birthday=birthday18)
        if transition is not None:
            ids = tuple(sorted((*ids, *_transition_proof(child, month, transition, end))))
        if available:
            result.append((child, ids))
    return result


STATUS = {
    Category.CHORNOBYL: {'category_1', 'category_2', 'qualified_presidium_award'},
    Category.STUDENT: {'student_no_budget_scholarship'},
    Category.DISABILITY: {'group_i', 'group_ii'},
    Category.HUMAN_RIGHTS: {'presidential_lifelong_human_rights_scholarship'},
    Category.COMBAT_ABROAD: {'combat_abroad_after_wwii_law3551'},
    Category.HIGHEST_AWARDS: {'hero_ukraine', 'hero_ussr', 'hero_socialist_labour',
        'full_glory_order', 'full_labour_glory_order', 'four_or_more_courage_medals'},
    Category.WWII_OR_DISABLED_COMBAT: {'wwii_combat', 'wwii_rear',
        'combat_abroad_after_wwii_disability_i', 'combat_abroad_after_wwii_disability_ii'},
    Category.PERSECUTION: {'concentration_camp_or_ghetto', 'wartime_forced_detention',
                           'repressed', 'rehabilitated'},
    Category.FORCED_REMOVAL: {'wwii_ussr_forced_removal_qualified_destination'},
    Category.BLOCKADE: {'leningrad_19410908_19440127'},
}


def _ground_candidate(claim: VerifiedClaim, ground: VerifiedGround, month: date, end: date,
                      norm: NormativeYear, wage: Decimal) -> Candidate:
    category = ground.category
    if not isinstance(category, Category):
        raise PSPBlocked('UNKNOWN_PSP_CATEGORY')
    def candidate(amount=ZERO, limit=norm.limit, reason='ELIGIBLE', children=(), docs=()):
        applicable = reason == 'ELIGIBLE'
        if applicable and wage > limit:
            applicable, reason = False, 'INCOME_ABOVE_LIMIT'
        return Candidate(category.value, (category,), amount, limit, applicable, reason, children, docs)
    if ground.began_on is not None and ground.began_on > end:
        return candidate(reason='STATUS_NOT_STARTED')
    lost, loss_this_month = _event_loss(claim, ground, month)
    if lost:
        return candidate(reason='STATUS_LOST_PREVIOUS_MONTH')
    if category == Category.BASE:
        return candidate(norm.base)
    if category in CHILD_CATEGORIES:
        children = _eligible_children(claim, ground, month, end)
        if category == Category.CHILDREN and len(children) < 2:
            return candidate(reason='FEWER_THAN_TWO_ELIGIBLE_CHILDREN')
        if not children:
            return candidate(reason='NO_ELIGIBLE_CHILDREN')
        docs = [identifier for _, identifiers in children for identifier in identifiers]
        if category == Category.SINGLE_PARENT:
            if ground.status not in {'single_mother', 'single_father', 'widow', 'widower', 'guardian', 'trustee'}:
                return candidate(reason='SINGLE_PARENT_STATUS_NOT_CONFIRMED')
            if ground.not_in_registered_marriage is None:
                raise PSPBlocked('MARITAL_STATUS_FACT_REQUIRED')
            if ground.not_in_registered_marriage is not True:
                if ground.status in {'widow', 'widower'}:
                    raise PSPBlocked('UNCLASSIFIED_REMARRIAGE_CESSATION_MONTH')
                return candidate(reason='REGISTERED_MARRIAGE_EXCLUDES_SINGLE_PARENT_STATUS')
            expected_relation = ground.status if ground.status in {'guardian', 'trustee'} else 'parent'
            if any(child.relationship != expected_relation for child, _ in children):
                raise PSPBlocked('SINGLE_PARENT_CHILD_RELATIONSHIP_MISMATCH')
            if any(event.kind == EventKind.REMARRIAGE and _month(event.occurred_on) <= month
                   for event in claim.events):
                raise PSPBlocked('UNCLASSIFIED_REMARRIAGE_CESSATION_MONTH')
            required = [frozenset({DocumentKind.PASSPORT})]
            if ground.status in {'widow', 'widower'}:
                required += [frozenset({DocumentKind.MARRIAGE}), frozenset({DocumentKind.SPOUSE_DEATH})]
            available, extra = _documents(ground.documents, subject='employee', end=end, required=tuple(required))
            if not available:
                return candidate(reason='REQUIRED_DOCUMENTS_NOT_RECEIVED')
            docs.extend(extra)
        multiplier = len(children) if claim.threshold_multiplier_elected else 1
        factor = D(1) if category == Category.CHILDREN else D('1.5')
        return candidate(norm.base * factor * len(children), norm.limit * multiplier,
                         children=tuple(sorted(child.key for child, _ in children)), docs=tuple(sorted(set(docs))))
    if ground.status not in STATUS[category]:
        return candidate(reason='CATEGORY_STATUS_NOT_CONFIRMED')
    required = {
        Category.CHORNOBYL: ({DocumentKind.CHORNOBYL},),
        Category.STUDENT: ({DocumentKind.STUDENT},),
        Category.DISABILITY: ({DocumentKind.ADULT_PENSION, DocumentKind.ADULT_MSEC},),
        Category.HUMAN_RIGHTS: ({DocumentKind.PRESIDENT_ACT},),
        Category.COMBAT_ABROAD: ({DocumentKind.COMBAT},),
        Category.HIGHEST_AWARDS: ({DocumentKind.AWARD},),
        Category.PERSECUTION: ({DocumentKind.PERSECUTION, DocumentKind.NAZI_VICTIM},),
        Category.FORCED_REMOVAL: ({DocumentKind.REMOVAL, DocumentKind.NAZI_VICTIM},),
        Category.BLOCKADE: ({DocumentKind.BLOCKADE},),
    }.get(category)
    if category == Category.WWII_OR_DISABLED_COMBAT:
        required = ({DocumentKind.WWII_REAR},) if ground.status == 'wwii_rear' else ({DocumentKind.COMBAT},)
        if ground.status.startswith('combat_abroad'):
            required += ({DocumentKind.ADULT_PENSION, DocumentKind.ADULT_MSEC},)
    if category == Category.PERSECUTION:
        required = ({DocumentKind.NAZI_VICTIM},) if ground.status == 'wartime_forced_detention' else ({DocumentKind.PERSECUTION},)
    documents = ground.documents
    if ground.began_on and any(event.kind == EventKind.STATUS_LOST and event.category == category
                              and event.occurred_on < ground.began_on for event in claim.events):
        documents = tuple(doc for doc in documents if doc.valid_from == ground.began_on)
        if not documents:
            raise PSPBlocked('STATUS_REACQUISITION_DOCUMENT_REQUIRED', category.value)
    available, ids = _documents(documents, subject='employee', end=end,
        required=tuple(frozenset(kinds) for kinds in required), allow_expired_month=loss_this_month)
    if not available:
        return candidate(reason='REQUIRED_DOCUMENTS_NOT_RECEIVED')
    factor = D('1.5') if category in ENHANCED_150 else D(2)
    return candidate(norm.base * factor, docs=ids)


def resolve_psp_entitlement(*, income_month: date, company_id: int, employee_id: int,
                            claim: VerifiedClaim | None, incomes: tuple[VerifiedIncome, ...],
                            normative: NormativeYear = NORMATIVE_2026,
                            regime: str = 'ordinary_employment') -> PSPDecision:
    # PCU169.2.3 has a separate application exception for civil servants.
    # This candidate implements the agreed ordinary-employment regime only.
    if regime != 'ordinary_employment':
        raise PSPBlocked('UNSUPPORTED_EMPLOYMENT_REGIME', regime)
    month = _month(income_month)
    if income_month != month:
        raise PSPBlocked('INCOME_MONTH_MUST_START_ON_FIRST_DAY')
    if normative != NORMATIVE_2026 or month.year != 2026:
        raise PSPBlocked('UNSUPPORTED_NORMATIVE_EDITION_OR_YEAR')
    end = date(month.year, month.month, monthrange(month.year, month.month)[1])
    seen, selected_sources, wage = set(), [], ZERO
    for source in incomes:
        if not source.id or source.id in seen:
            raise PSPBlocked('DUPLICATED_INCOME_SOURCE')
        seen.add(source.id)
        if source.company_id != company_id or source.employee_id != employee_id:
            raise PSPBlocked('INCOME_OWNERSHIP_MISMATCH')
        if _month(source.income_month) != source.income_month or not isinstance(source.kind, IncomeKind):
            raise PSPBlocked('UNCLASSIFIED_INCOME_SOURCE')
        amount = _money(source.amount)
        if amount < 0 and not source.reviewed_adjustment:
            raise PSPBlocked('UNREVIEWED_NEGATIVE_INCOME')
        if source.income_month == month and source.kind in WAGE_KINDS:
            wage += amount
            selected_sources.append(source.id)
    if wage < 0:
        raise PSPBlocked('NEGATIVE_MONTHLY_WAGE')
    def finish(reason, candidates=(), selected=None):
        applied = min(wage, selected.entitlement) if selected else ZERO
        return PSPDecision(month, 'APPLIED' if applied else 'NOT_APPLIED', reason, wage,
            selected.entitlement if selected else ZERO, selected.income_limit if selected else None,
            applied, selected.key if selected else None, tuple(candidates), normative.version,
            normative.status, tuple(sorted(selected_sources)))
    if claim is None:
        return finish('NO_APPLICATION')
    if claim.company_id != company_id or claim.employee_id != employee_id:
        raise PSPBlocked('CLAIM_OWNERSHIP_MISMATCH')
    if (not claim.id or not claim.grounds or len({ground.category for ground in claim.grounds}) != len(claim.grounds)
            or any(not child.key for child in claim.children)
            or len({child.key for child in claim.children}) != len(claim.children)):
        raise PSPBlocked('INVALID_CLAIM_MEMBERSHIP')
    by_document = {}
    for doc in (claim.application, *(doc for ground in claim.grounds for doc in ground.documents),
                *(doc for child in claim.children for doc in child.documents)):
        previous = by_document.setdefault(doc.id, doc)
        if previous != doc:
            raise PSPBlocked('INCONSISTENT_DOCUMENT_SNAPSHOT', doc.id)
    if claim.application.received_on != claim.received_on:
        raise PSPBlocked('APPLICATION_RECEIPT_MISMATCH')
    available, _ = _documents((claim.application,), subject='employee', end=end,
                             required=(frozenset({DocumentKind.APPLICATION}),))
    if not available:
        return finish('APPLICATION_NOT_RECEIVED_IN_MONTH')
    if not claim.employer_elected:
        return finish('EMPLOYER_NOT_ELECTED')
    if claim.prohibited_simultaneous_budget_income is None:
        raise PSPBlocked('SIMULTANEOUS_BUDGET_INCOME_STATUS_UNKNOWN')
    if claim.prohibited_simultaneous_budget_income:
        return finish('PROHIBITED_SIMULTANEOUS_BUDGET_INCOME')
    if claim.threshold_multiplier_elected and claim.other_parent_not_using_multiplier is not True:
        raise PSPBlocked('CHILD_THRESHOLD_ELECTION_NOT_PROVEN')
    episode = claim.employment_episode
    if episode is not None:
        if (len(episode.source_sha256) != 64 or any(c not in '0123456789abcdef' for c in episode.source_sha256)
                or episode.not_applied_reason not in {None, 'AFTER_LAST_ELIGIBLE_EMPLOYEE_MONTH',
                    'REEMPLOYMENT_REQUIRES_NEW_APPROVED_APPLICATION'}
                or any(type(day) is not date for day in episode.superseded_termination_dates)):
            raise PSPBlocked('INVALID_NATIVE_EMPLOYMENT_EPISODE_PROOF')
        if episode.not_applied_reason:
            return finish(episode.not_applied_reason)
    for event in claim.events:
        if not isinstance(event.kind, EventKind) or not event.proof_id or type(event.occurred_on) is not date:
            raise PSPBlocked('UNVERIFIED_LIFECYCLE_EVENT')
        if event.kind in {EventKind.TERMINATION, EventKind.EMPLOYEE_DEATH, EventKind.RESIDENCY_LOST}:
            resumed = (event.kind == EventKind.TERMINATION and episode is not None
                       and event.occurred_on in episode.superseded_termination_dates)
            if _month(event.occurred_on) < month and not resumed:
                return finish('AFTER_LAST_ELIGIBLE_EMPLOYEE_MONTH')
        if event.kind == EventKind.VIOLATION and _month(event.occurred_on) <= month:
            paid = claim.verified_full_violation_repayment_on
            if paid is None:
                return finish('RIGHT_SUSPENDED_BY_169_2_4')
            if not claim.full_repayment_proof_id or paid < event.occurred_on:
                raise PSPBlocked('INVALID_FULL_REPAYMENT_PROOF')
            if _month(paid) >= month:
                return finish('RESTORATION_STARTS_MONTH_AFTER_FULL_REPAYMENT')
    # PCU 169.2.1 / DPS ZIR 27413. Actual prior use is a monthly bar, not
    # a finding of a violation. Preserve any stronger existing suspension.
    if any(event.kind == EventKind.PRIOR_EMPLOYER_PSP and _month(event.occurred_on) == month
           for event in claim.events):
        return finish('PSP_ALREADY_APPLIED_BY_PREVIOUS_EMPLOYER')
    candidates = [_ground_candidate(claim, ground, month, end, normative, wage) for ground in claim.grounds]
    normal = next((candidate for candidate in candidates if candidate.categories == (Category.CHILDREN,)), None)
    disabled = next((candidate for candidate in candidates if candidate.categories == (Category.DISABLED_CHILD,)), None)
    if normal and disabled and len(normal.child_keys) >= 2 and disabled.child_keys:
        if not set(disabled.child_keys) <= set(normal.child_keys):
            raise PSPBlocked('DISABLED_CHILD_NOT_IN_COMBINED_CHILD_SCOPE')
        # Exception169.3.1: disabled child consumes150%, never100%+150%.
        ordinary_count = len(set(normal.child_keys) - set(disabled.child_keys))
        entitlement = normative.base * ordinary_count + normative.base * D('1.5') * len(disabled.child_keys)
        limit = normative.limit * (len(normal.child_keys) if claim.threshold_multiplier_elected else 1)
        candidates.append(Candidate('children_combined', (Category.CHILDREN, Category.DISABLED_CHILD),
            entitlement, limit, wage <= limit, 'ELIGIBLE' if wage <= limit else 'INCOME_ABOVE_LIMIT',
            normal.child_keys, tuple(sorted(set(normal.document_ids + disabled.document_ids)))))
    applicable = [candidate for candidate in candidates if candidate.applicable]
    if not applicable:
        return finish('NO_APPLICABLE_CANDIDATE', candidates)
    # Stable explanatory tie-break. No category is added to another except the
    # explicit statutory children combination above.
    chosen = sorted(applicable, key=lambda candidate: (-candidate.entitlement, -candidate.income_limit, candidate.key))[0]
    return finish('ZERO_ELIGIBLE_WAGE' if wage == 0 else 'ELIGIBLE', candidates, chosen)

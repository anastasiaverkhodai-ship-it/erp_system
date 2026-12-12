"""Pure recovery arithmetic for authenticated native facts, not an approval API.

The native adapter must reload immutable reviews, complete correction batches,
actual taxable-income settlements and external documents. A dataclass instance
is never authorization. No default salary deduction percentage is invented.
"""
from dataclasses import dataclass
from datetime import date
from decimal import Decimal as D
from enum import Enum
import re

ZERO = D('0.00')
SHA = re.compile(r'^[0-9a-f]{64}$')


class RecoveryError(ValueError):
    pass


class RecoveryKind(str, Enum):
    RECALCULATION = 'pcu_169_4_4'
    VIOLATION = 'pcu_169_2_4'


def money(value, label='money', *, negative=False):
    if not isinstance(value, D) or not value.is_finite() or value != value.quantize(D('.01')):
        raise RecoveryError(label + ': finite Decimal cents required')
    if not negative and value < ZERO:
        raise RecoveryError(label + ': negative value')
    return value


def identity(value, label='identity'):
    if type(value) is not int or value <= 0:
        raise RecoveryError(label + ': positive native integer required')
    return value


def day(value):
    if type(value) is not date:
        raise RecoveryError('Native calendar date required')
    return value


def digest(value):
    if type(value) is not str or SHA.fullmatch(value) is None:
        raise RecoveryError('Exact authenticated source SHA256 required')
    return value


def next_month(value):
    day(value)
    return date(value.year + (value.month == 12), 1 if value.month == 12 else value.month + 1, 1)


@dataclass(frozen=True)
class TaxCorrectionFact:
    revision_id: int
    period_id: int
    company_id: int
    employee_id: int
    correction_date: date
    original_pit: D
    replacement_pit: D
    original_net: D
    replacement_net: D
    original_gross: D
    replacement_gross: D
    other_financial_components_unchanged: bool
    request_id: int
    review_id: int
    source_sha256: str


@dataclass(frozen=True)
class AssessedDebt:
    kind: RecoveryKind
    principal: D
    penalty: D
    correction_revision_ids: tuple[int, ...]
    assessed_on: date
    violation_ids: tuple[str, ...]


def assess_debt(*, company_id, employee_id, kind, expected_revision_ids,
                corrections, violation_ids=(), assessed_on=None):
    """Net the complete authentic batch; no selection of only positive months."""
    identity(company_id); identity(employee_id)
    if not isinstance(kind, RecoveryKind):
        raise RecoveryError('Unknown statutory recovery kind')
    expected = tuple(sorted(expected_revision_ids))
    if not expected or len(set(expected)) != len(expected):
        raise RecoveryError('Complete unique native correction membership required')
    if tuple(sorted(f.revision_id for f in corrections)) != expected:
        raise RecoveryError('Incomplete or duplicate reviewed correction membership')
    principal = ZERO
    for f in corrections:
        for value in (f.revision_id, f.period_id, f.request_id, f.review_id):identity(value)
        digest(f.source_sha256); day(f.correction_date)
        if f.company_id != company_id or f.employee_id != employee_id:
            raise RecoveryError('Cross-company or cross-employee correction source')
        for value in (f.original_pit, f.replacement_pit, f.original_net, f.replacement_net,
                      f.original_gross, f.replacement_gross):money(value)
        delta = f.replacement_pit-f.original_pit
        if (f.original_gross != f.replacement_gross or f.other_financial_components_unchanged is not True
                or f.replacement_net-f.original_net != -delta):
            raise RecoveryError('PSP-only recovery must reconcile to unchanged income and exact PIT/net delta')
        principal += delta
    if principal <= ZERO:
        raise RecoveryError('No positive net underpayment; do not fabricate debt or penalty')
    ids = tuple(sorted(violation_ids))
    if len(set(ids)) != len(ids) or any(type(v) is not str or not v.strip() for v in ids):
        raise RecoveryError('Invalid native violation membership')
    if kind == RecoveryKind.VIOLATION and not ids:
        raise RecoveryError('100 percent penalty requires actual reviewed violation evidence')
    if kind == RecoveryKind.RECALCULATION and ids:
        raise RecoveryError('Ordinary recalculation cannot disguise a violation case')
    latest=max(f.correction_date for f in corrections)
    effective=latest if assessed_on is None else day(assessed_on)
    if effective<latest:raise RecoveryError('Assessment cannot predate completed recalculation')
    return AssessedDebt(kind, principal, principal if kind == RecoveryKind.VIOLATION else ZERO,
                        expected, effective, ids)


@dataclass(frozen=True)
class RecoveryEvent:
    id: int
    kind: str  # withholding / taxpayer_payment / annual_transfer / reversal
    occurred_on: date
    principal: D
    penalty: D
    source_proof_sha256: str
    reverses_id: int | None = None


@dataclass(frozen=True)
class RecoveryPosition:
    principal_collected: D
    penalty_collected: D
    principal_outstanding: D
    penalty_outstanding: D
    annual_transfer_principal: D
    annual_transfer_penalty: D
    fully_repaid_on: date | None
    active_event_ids: tuple[int, ...]


def position(debt, events, *, as_of):
    """Annual declaration transfer never counts as payment; reversal undoes proof."""
    day(as_of)
    seen={}; reversed_ids=set()
    ordered=sorted(events,key=lambda e:(e.occurred_on,e.id))
    principal=penalty=transferred_p=transferred_f=ZERO
    full_on=None
    for e in ordered:
        identity(e.id);day(e.occurred_on);digest(e.source_proof_sha256)
        money(e.principal);money(e.penalty)
        if e.id in seen or e.kind not in {'withholding','taxpayer_payment','annual_transfer','reversal'}:
            raise RecoveryError('Duplicate event identity or unknown event kind')
        if e.occurred_on<debt.assessed_on or e.principal+e.penalty<=ZERO:
            raise RecoveryError('Recovery cannot predate assessment or be an empty event')
        if e.kind=='reversal':
            original=seen.get(e.reverses_id)
            if (original is None or original.kind=='reversal' or original.id in reversed_ids
                    or e.principal!=original.principal or e.penalty!=original.penalty):
                raise RecoveryError('Reversal must exactly undo one active earlier native event')
            reversed_ids.add(original.id)
        elif e.reverses_id is not None:
            raise RecoveryError('Only reversals may reference an earlier event')
        seen[e.id]=e
        if e.occurred_on>as_of:continue
        sign=-1 if e.kind=='reversal' else 1
        effective_kind=seen[e.reverses_id].kind if sign<0 else e.kind
        if effective_kind=='annual_transfer':
            transferred_p+=sign*e.principal; transferred_f+=sign*e.penalty
        else:
            principal+=sign*e.principal;penalty+=sign*e.penalty
        if (principal<ZERO or penalty<ZERO or principal>debt.principal or penalty>debt.penalty
                or transferred_p<ZERO or transferred_f<ZERO):
            raise RecoveryError('Overcollection or inconsistent reversal')
        # A transfer is disclosure of outstanding debt at that time, not an
        # additional liability or a receipt. Later actual personal payment is legal.
        if effective_kind=='annual_transfer' and sign>0 and (
            transferred_p>debt.principal-principal or transferred_f>debt.penalty-penalty):
            raise RecoveryError('Annual disclosure exceeds actual uncollected amounts')
        if principal==debt.principal and penalty==debt.penalty:
            full_on=e.occurred_on if full_on is None else full_on
        else:full_on=None
    active=tuple(sorted(e.id for e in events if e.occurred_on<=as_of and e.kind!='reversal'
                        and not any(r.kind=='reversal' and r.reverses_id==e.id and r.occurred_on<=as_of for r in events)))
    return RecoveryPosition(principal,penalty,debt.principal-principal,debt.penalty-penalty,
                            transferred_p,transferred_f,full_on,active)


@dataclass(frozen=True)
class VerifiedIncomeCapacity:
    """Loaded by DB adapter from exact current calculation/payment/limit proof."""
    company_id: int
    employee_id: int
    income_calculation_id: int
    occurred_on: date
    native_net_before_recovery: D
    protected_or_non_taxable_net: D
    competing_withholdings: D
    already_reserved: D
    reviewed_total_collection_ceiling: D
    limit_authority_sha256: str
    income_source_sha256: str


@dataclass(frozen=True)
class CollectionPlan:
    principal: D
    penalty: D
    additional_cash_reduction: D
    cash_after: D
    zero_cash: bool


def plan_collection(*, company_id, employee_id, debt, remaining, income, principal, penalty):
    identity(company_id);identity(employee_id);identity(income.income_calculation_id)
    if (income.company_id,income.employee_id)!=(company_id,employee_id):
        raise RecoveryError('Recovery income has wrong company or employee')
    day(income.occurred_on);digest(income.limit_authority_sha256);digest(income.income_source_sha256)
    if income.occurred_on<debt.assessed_on:
        raise RecoveryError('Cannot backdate collection before recognized obligation')
    for value in (principal,penalty,income.native_net_before_recovery,
            income.protected_or_non_taxable_net,income.competing_withholdings,income.already_reserved,
            income.reviewed_total_collection_ceiling):money(value)
    if principal+penalty<=ZERO or principal>remaining.principal_outstanding or penalty>remaining.penalty_outstanding:
        raise RecoveryError('Collection exceeds exact remaining principal or penalty')
    if penalty and debt.kind!=RecoveryKind.VIOLATION:
        raise RecoveryError('Ordinary recalculation has no automatic 100 percent penalty')
    eligible=income.native_net_before_recovery-income.protected_or_non_taxable_net-income.competing_withholdings-income.already_reserved
    total=principal+penalty
    if eligible<ZERO or total>eligible or total>income.reviewed_total_collection_ceiling:
        raise RecoveryError('Collection exceeds authenticated taxable income or independently evidenced legal ceiling')
    # Reviewed recognition reclassifies the principal already in statutory PIT
    # to an actual employee receivable and restores net payable. Collection is
    # now a separate genuine receivable settlement within the evidenced limit.
    current_cash=income.native_net_before_recovery-income.competing_withholdings-income.already_reserved
    cash=current_cash-total
    if cash<income.protected_or_non_taxable_net:
        raise RecoveryError('Cannot consume protected/non-taxable income')
    return CollectionPlan(principal,penalty,total,cash,cash==ZERO)



@dataclass(frozen=True)
class EmployerRepaymentProof:
    employer_key: str
    employee_subject_sha256: str
    violation_ids: tuple[str,...]
    principal: D
    penalty: D
    principal_paid: D
    penalty_paid: D
    fully_repaid_on: date | None
    withdrawal_received_on: date
    document_sha256: str
    independent_review_sha256: str
    issued_on: date
    received_on: date


@dataclass(frozen=True)
class RestorationPlan:
    fully_repaid_on: date
    eligible_from: date
    employer_keys: tuple[str,...]
    violation_ids: tuple[str,...]
    evidence_hashes: tuple[str,...]


def plan_restoration(*, employee_subject_sha256, violation_ids, complete_employer_keys,
                     employer_scope_review_sha256, proofs, as_of):
    """All employers and both amounts; no client-supplied restoration date."""
    digest(employee_subject_sha256);digest(employer_scope_review_sha256);day(as_of)
    employers=tuple(sorted(complete_employer_keys));violations=tuple(sorted(violation_ids))
    if (not employers or len(set(employers))!=len(employers) or any(not x.strip() for x in employers)
            or not violations or len(set(violations))!=len(violations)):
        raise RecoveryError('Complete independently reviewed employer/violation membership required')
    if tuple(sorted(p.employer_key for p in proofs))!=employers:
        raise RecoveryError('Missing, duplicate or unlisted employer repayment proof')
    dates=[];hashes=[]
    for p in proofs:
        for value in (p.document_sha256,p.independent_review_sha256):digest(value)
        for value in (p.principal,p.penalty,p.principal_paid,p.penalty_paid):money(value)
        for value in (p.withdrawal_received_on,p.issued_on,p.received_on):day(value)
        if p.employee_subject_sha256!=employee_subject_sha256 or tuple(sorted(p.violation_ids))!=violations:
            raise RecoveryError('Repayment statement concerns another taxpayer or violation scope')
        if p.penalty!=p.principal or p.principal_paid!=p.principal or p.penalty_paid!=p.penalty:
            raise RecoveryError('169.2.4 restoration requires full principal and its 100 percent penalty at every employer')
        if p.principal == ZERO and p.penalty == ZERO:
            # A genuine independently verified no-liability employer statement
            # is required, but inventing a zero-value payment date is forbidden.
            if p.fully_repaid_on is not None or not p.withdrawal_received_on<=p.issued_on<=p.received_on<=as_of:
                raise RecoveryError('Zero-liability statement must not fabricate a repayment')
            hashes.extend((p.document_sha256,p.independent_review_sha256))
            continue
        if p.fully_repaid_on is None:
            raise RecoveryError('No actual full repayment date')
        day(p.fully_repaid_on)
        if not (p.withdrawal_received_on<=p.fully_repaid_on<=p.issued_on<=p.received_on<=as_of):
            raise RecoveryError('Repayment document chronology or receipt does not support restoration')
        dates.append(p.fully_repaid_on);hashes.extend((p.document_sha256,p.independent_review_sha256))
    if not dates:raise RecoveryError('No positive native repayment obligation to restore')
    paid=max(dates)
    return RestorationPlan(paid,next_month(paid),employers,violations,tuple(sorted(hashes)))

"""Reconcile reviewed external sources without assigning a nominal wage to a month."""
from calendar import monthrange
from datetime import timedelta
from decimal import Decimal as D, ROUND_HALF_UP

from app.services.payroll_sick_allocation import maximum_contribution_base
from app.services.payroll_sick_leave_service import PayrollSickLeaveDerivationError as Error


def _month_end(month):
    return month.replace(day=monthrange(month.year, month.month)[1])


def _coverage(basis):
    """Own completed/short excluded reference, if any. First day has none."""
    cursor, end = basis['reference_period_start'], basis['reference_period_end']
    if cursor is None and end is None:
        return {}
    if cursor is None or end is None or cursor > end:
        raise Error('Invalid excluded reference dates')
    required = {}
    while cursor <= end:
        through = min(_month_end(cursor), end)
        required[cursor.replace(day=1)] = through
        cursor = through + timedelta(days=1)
    return required


def _require_independent_reference(employed_from, case_start, facts):
    """Check the other job's own window when no local days overlap (1266, 25–27, 30).

    Only check coverage. The other employer's days, exclusions, wage and
    average remain its own documented facts. No synthetic zero months.
    """
    month = case_start.replace(day=1)
    first = employed_from if employed_from.day == 1 else _month_end(employed_from) + timedelta(days=1)
    start = max(first, month.replace(year=month.year - 1))
    end = month - timedelta(days=1)
    if start > end:
        # No completed month, so include the actual days before the case.
        start, end = employed_from, case_start - timedelta(days=1)
    required = _coverage(dict(reference_period_start=start, reference_period_end=end))
    if any(key not in facts or facts[key][0] < through for key, through in required.items()):
        raise Error('Replacement requires evidence for the other employer’s own reference period')


def external_replacement_proof(basis, packet):
    required = _coverage(basis)
    employers = []
    actual = {}
    case_month = []
    no_history = []
    for certificate in sorted(packet.certificates, key=lambda row: row.employer_identifier):
        employer = certificate.employer_identifier
        average_doc = certificate.case_average_document
        if average_doc is None or average_doc.issued_on < packet.case_start:
            raise Error('The other-employer first-day average must be documented for this case')
        facts = {}
        for row in certificate.months:
            end = row.covered_through or _month_end(row.month)
            if certificate.document.issued_on < end:
                raise Error('Other-employer certificate predates the reported earnings interval')
            if end < certificate.employed_from and row.contribution_bearing_earnings:
                raise Error('Other-employer wages predate the documented employment')
            facts[row.month] = (end, row.contribution_bearing_earnings)
            actual.setdefault(row.month, {})[employer] = facts[row.month]
        for month, end in required.items():
            if certificate.employed_from <= end and (month not in facts or facts[month][0] < end):
                raise Error('Other-employer certificate must cover every applicable excluded reference month')
        fact = certificate.case_month
        if fact is not None:
            case_month.append(fact.model_dump(mode='json'))
        if facts and certificate.employed_from == packet.case_start:
            raise Error('First-day employment cannot be evidenced by prior zero earnings rows')
        # Local day one and an excluded period ending before this job
        # started both leave its entire reference window unchecked above.
        if facts and (not required or certificate.employed_from > max(required.values())):
            _require_independent_reference(certificate.employed_from, packet.case_start, facts)
        if not facts:
            # The schema permits [] only when employment actually began on
            # the case date, with a dated contractual amount and separate
            # average proof. Never backfill any month with zero.
            if (fact is None or fact.amount_kind != 'contractual_salary'
                    or certificate.employed_from != packet.case_start
                    or certificate.document.issued_on < packet.case_start
                    or average_doc.issuer != certificate.document.issuer):
                raise Error('Missing historical earnings require documentary first-day employment')
            raw = fact.amount / D('30.44')
            if certificate.case_average_daily not in {
                    raw.quantize(D('0.01'), rounding=ROUND_HALF_UP),
                    raw.quantize(D('0.0001'), rounding=ROUND_HALF_UP)}:
                raise Error('First-day average differs from the documented other-employer salary')
            no_history.append(employer)
        employers.append(dict(employer_identifier=employer,
            employment_kind=certificate.employment_kind, employed_from=certificate.employed_from.isoformat(),
            source_kind=certificate.source_kind, certificate_sha256=certificate.document.sha256,
            average_sha256=average_doc.sha256, average_daily=str(certificate.case_average_daily)))

    months = []
    for month, observed in sorted(actual.items()):
        jobs = [dict(employer_identifier=key, covered_through=end.isoformat(),
                     contribution_bearing_earnings=str(amount))
                for key, (end, amount) in sorted(observed.items())]
        total = sum((amount for _, amount in observed.values()), D(0))
        missing = [c['employer_identifier'] for c in employers
                   if c['employer_identifier'] not in observed]
        try:
            maximum = maximum_contribution_base(month)
        except ValueError as exc:
            raise Error('Unverified external replacement reference year') from exc
        months.append(dict(month=month.isoformat(), observed=jobs, employers_without_month_source=missing,
            observed_total=str(total), maximum=str(maximum),
            observed_comparison='ABOVE_MAXIMUM' if total > maximum else 'WITHIN_MAXIMUM'))

    return dict(schema='external-replacement-source-v1', scope='SOURCE_RECONCILIATION_ONLY',
        normative_allocation='PENDING_NORMATIVE_DECISION', approval='PENDING_INDEPENDENT_REVIEW',
        employers=employers, actual_months=months, documented_first_day_employers=no_history,
        case_month_information=case_month, own_nominal_salary=format(D(basis['eligible_earnings']).normalize(), 'f'),
        own_method=basis['basis_method'], own_contract_id=packet.employment_contract_id,
        medical_case_reference=packet.medical_case_reference, case_start=packet.case_start.isoformat())

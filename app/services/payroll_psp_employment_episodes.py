"""Native employer scope for PSP after documented employment interruptions.

Contract intervals are evidence of employer membership, not a new tax rule.
Only overlapping intervals continue one employer relationship: a later start
after every earlier contract has ended is a new bounded employment episode.
No current claim can erase historical termination/violation facts.
"""
from calendar import monthrange
from datetime import date
from app.services.payroll_psp_proof import digest
from app.services.payroll_psp_resolver import PSPBlocked, VerifiedEmploymentEpisode


def _day(value):
    return value if type(value) is date else date.fromisoformat(value)


def employer_episodes(contracts, *, company_id, employee_id, through_day):
    """Use the complete native noncancelled employer set through the month."""
    normalized, identifiers = [], set()
    for row in contracts:
        value = row if isinstance(row, dict) else {key: getattr(row, key) for key in
            ('id', 'company_id', 'employee_id', 'start_date', 'end_date', 'status', 'employment_kind')}
        if value['company_id'] != company_id or value['employee_id'] != employee_id:
            raise PSPBlocked('EMPLOYMENT_EPISODE_OWNERSHIP_MISMATCH')
        if value['status'] == 'cancelled':
            continue
        start, end = _day(value['start_date']), _day(value['end_date']) if value['end_date'] else None
        if start > through_day:
            continue
        if (type(value['id']) is not int or value['id'] <= 0 or value['id'] in identifiers
                or value['employment_kind'] not in {'primary', 'internal_secondary', 'external_secondary'}
                or value['status'] not in {'active', 'ended'} or (end and end < start)
                or (value['status'] == 'active') != (end is None)):
            raise PSPBlocked('INVALID_NATIVE_EMPLOYMENT_EPISODE')
        identifiers.add(value['id'])
        normalized.append(dict(id=value['id'], company_id=company_id, employee_id=employee_id,
            start_date=start.isoformat(), end_date=end.isoformat() if end else None,
            status=str(value['status'].value if hasattr(value['status'], 'value') else value['status']),
            employment_kind=value['employment_kind']))
    normalized.sort(key=lambda row: (row['start_date'], row['id']))
    episodes = []
    for row in normalized:
        if not episodes or (episodes[-1]['end_date'] is not None
                and row['start_date'] > episodes[-1]['end_date']):
            episodes.append(dict(start_date=row['start_date'], end_date=row['end_date'], contract_ids=[row['id']]))
        else:
            last = episodes[-1]
            last['contract_ids'].append(row['id'])
            last['end_date'] = (None if last['end_date'] is None or row['end_date'] is None
                                else max(last['end_date'], row['end_date']))
    for episode in episodes:
        episode['contract_ids'].sort()
    return sorted(normalized, key=lambda row: row['id']), episodes


def _entitlement_facts(facts):
    """Conservative unchanged case: preserve exact ground/document membership."""
    value = {key: item for key, item in facts.items() if key not in {'events', 'application_document_id'}}
    value['grounds'] = sorted(value['grounds'], key=lambda row: row['category'])
    value['children'] = sorted(value.get('children', []), key=lambda row: row['key'])
    return value


def employment_episode_proof(*, company_id, employee_id, income_month, contracts,
                             claim_context, approved_claims):
    """Return an additive proof, or None for unchanged continuous employment.

    approved_claims maps native IDs to the already verified claim data; its
    membership must exactly equal the approved context lineage. All history is
    retained. The currently supported same-month rehire uses unchanged factual
    entitlement and the existing all-peer, once-per-month income calculation.
    """
    if type(income_month) is not date or income_month.day != 1:
        raise PSPBlocked('INCOME_MONTH_MUST_START_ON_FIRST_DAY')
    end = date(income_month.year, income_month.month, monthrange(income_month.year, income_month.month)[1])
    rows, episodes = employer_episodes(contracts, company_id=company_id,
        employee_id=employee_id, through_day=end)
    if set(approved_claims) != {row['claim_id'] for row in claim_context['approved_lineage']}:
        raise PSPBlocked('EMPLOYMENT_APPROVED_CLAIM_MEMBERSHIP_MISMATCH')
    termination_events = [event for event in claim_context['lifecycle_events']
                          if event['kind'] == 'employment_termination']
    if any(event.get('subject_key') != 'employee' or event.get('category') is not None
           or event['occurred_on'] not in {episode['end_date'] for episode in episodes}
           for event in termination_events):
        raise PSPBlocked('EMPLOYER_TERMINATION_CONTRADICTS_NATIVE_CONTRACTS')
    if len(episodes) <= 1 and not termination_events:
        # No new field/version for unaffected historical source contexts.
        return None
    selected_id = claim_context['entitlement_claim_id']
    selected_data = approved_claims.get(selected_id)
    selected = episodes[-1] if episodes else None
    application_id = selected_data['facts']['application_document_id'] if selected_data else None
    reference = next((row for row in claim_context['approved_lineage'] if row['claim_id'] == selected_id), None)
    received = _day(reference['application_received_on']) if reference else None
    reason, same_month, prior_claim_id = None, None, None
    if selected is None or (selected['end_date'] is not None and _day(selected['end_date']) < income_month):
        reason = 'AFTER_LAST_ELIGIBLE_EMPLOYEE_MONTH'
    elif len(episodes) > 1:
        start = _day(selected['start_date'])
        if received is None or received < start:
            reason = 'REEMPLOYMENT_REQUIRES_NEW_APPROVED_APPLICATION'
        elif start.replace(day=1) == income_month:
            # A different ground/document set requires a reviewed selector for
            # that final month; do not silently upgrade from the newest claim.
            previous_end = _day(episodes[-2]['end_date'])
            if previous_end.replace(day=1) == income_month:
                prior = [row for row in claim_context['approved_lineage']
                    if _day(row['application_received_on']) <= previous_end]
                if prior:
                    prior_claim_id = prior[-1]['claim_id']
                    previous = approved_claims[prior_claim_id]
                    if (_entitlement_facts(previous['facts']) != _entitlement_facts(selected_data['facts'])
                            or previous['facts']['application_document_id'] == application_id):
                        raise PSPBlocked('SAME_MONTH_REEMPLOYMENT_CHANGED_ENTITLEMENT_REQUIRES_REVIEWED_SELECTOR')
                same_month = 'UNCHANGED_ENTITLEMENT_SINGLE_EMPLOYEE_MONTH'
    superseded = sorted({event['occurred_on'] for event in termination_events
                         if reason is None and selected is not None
                         and event['occurred_on'] < selected['start_date']})
    body = dict(schema='psp-employment-episodes-v1', company_id=company_id, employee_id=employee_id,
        income_month=income_month.isoformat(), contracts=rows, episodes=episodes,
        selected_episode_start=selected['start_date'] if selected else None,
        selected_application_document_id=application_id,
        selected_application_received_on=received.isoformat() if received else None,
        previous_application_claim_id=prior_claim_id, same_month_scope=same_month,
        superseded_termination_dates=superseded, not_applied_reason=reason)
    return dict(body, source_sha256=digest(body))


def verified_employment_episode(proof):
    if (proof.get('schema') != 'psp-employment-episodes-v1'
            or proof.get('source_sha256') != digest({key: value for key, value in proof.items() if key != 'source_sha256'})):
        raise PSPBlocked('INVALID_NATIVE_EMPLOYMENT_EPISODE_PROOF')
    return VerifiedEmploymentEpisode(proof['source_sha256'],
        tuple(_day(value) for value in proof['superseded_termination_dates']), proof['not_applied_reason'])


async def load_employment_episode_proof(db, *, company_id, employee_id, income_month,
                                       claim_context, approved_claims):
    from sqlalchemy import select
    from app.models.employment_contract import EmploymentContract
    rows = list((await db.scalars(select(EmploymentContract).where(
        EmploymentContract.company_id == company_id, EmploymentContract.employee_id == employee_id,
        EmploymentContract.status != 'cancelled').order_by(EmploymentContract.id)
        .execution_options(populate_existing=True))).all())
    return employment_episode_proof(company_id=company_id, employee_id=employee_id,
        income_month=income_month, contracts=rows, claim_context=claim_context, approved_claims=approved_claims)

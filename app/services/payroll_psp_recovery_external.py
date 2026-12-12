"""Record a verified annual declaration. No cash, PIT settlement or forgiveness."""
from datetime import date

from sqlalchemy import select, text

from app.models.payroll_psp_recovery import PayrollPSPRecoveryEvent as Event
from app.services.payroll_mutation_guard import serialized_payroll_mutation
from app.services.payroll_psp_recovery_plan import RecoveryError as Error, RecoveryEvent, position
from app.services.payroll_psp_recovery_service import case_record, recovery_position
from app.services.payroll_psp_recovery_source import verified_evidence
from app.services.payroll_tax_policy_correction_source import canonical, snapshot_row, source_hash


def require_annual_remainder(case, facts, document, current):
    """Allow only exact, independently evidenced, completed-year disclosures.

    Early filing and amended partial transfers require separate review. These
    are limits of this workflow and do not impose new filing deadlines.
    """
    when = facts.statement_received_on
    if not (case.assessed_on <= when <= document.received_on and document.issued_on <= document.received_on):
        raise Error('Annual declaration dates do not reconcile to assessment and actual receipt')
    if when <= date(facts.tax_year, 12, 31) or document.issued_on <= date(facts.tax_year, 12, 31):
        raise Error('Completed tax year required for this annual declaration workflow')
    if current.annual_transfer_principal or current.annual_transfer_penalty:
        raise Error('Annual obligation already disclosed, review or reverse before replacement')
    if ((facts.principal, facts.penalty) != (current.principal_outstanding, current.penalty_outstanding)
            or facts.principal + facts.penalty <= 0):
        raise Error('Annual declaration must identify the exact outstanding principal and penalty')
    if case.kind == 'pcu_169_4_4':
        if facts.termination_contract_id is None or facts.penalty:
            raise Error('Ordinary annual transfer requires the actual final employment contract')
    elif case.kind == 'pcu_169_2_4':
        if facts.termination_contract_id is not None or facts.tax_year != case.assessed_on.year:
            raise Error('Violation declaration must identify the assessed year without a termination')
    else:
        raise Error('Unknown annual recovery branch')


@serialized_payroll_mutation(Error)
async def record_external_recovery_event(db, *, company_id, case_id, data, actor_id):
    payload = {'case_id': case_id, **data.model_dump(mode='json')}
    fingerprint = source_hash(payload)
    old = await db.scalar(select(Event).where(Event.company_id == company_id, Event.request_key == data.request_key))
    if old:
        if old.case_id != case_id or old.fingerprint != fingerprint:
            raise Error('External recovery event request conflict')
        return old
    case = await case_record(db, company_id=company_id, case_id=case_id)
    evidence, facts, document = await verified_evidence(
        db, company_id=company_id, employee_id=case.employee_id, evidence_id=data.evidence_id)
    if facts.kind not in {'personal_repayment', 'annual_declaration'} or facts.case_id != case.id:
        raise Error('Actual employee declaration/payment proof must identify exact recovery case')
    if facts.kind == 'personal_repayment':
        raise Error('Actual personal budget receipt retained; application requires coordinated native PIT remittance '
                    'allocation to prevent duplicate liability settlement')
    occurred = facts.statement_received_on
    case, review, debt, events, current = await recovery_position(
        db, company_id=company_id, case_id=case_id, as_of=occurred)
    if any(e.occurred_on > occurred for e in events):
        raise Error('Cannot insert financial event behind already recorded recovery chronology')
    require_annual_remainder(case, facts, document, current)
    settlement = None
    if case.kind == 'pcu_169_4_4':
        # The insert trigger independently rebuilds this same proof. A mere
        # end date on a contract cannot establish an employer-wide shortfall.
        settlement = await db.scalar(text('SELECT erp_pspr_final_settlement(:co,:debt,:contract)'),
            dict(co=company_id, debt=case_id, contract=facts.termination_contract_id))
        if not settlement or date.fromisoformat(settlement['ended_on']).year != facts.tax_year:
            raise Error('169.4.4 requires a verified final settlement and underpayment above final taxable income')
    body = canonical({
        'schema': 'psp-recovery-annual-disclosure-v2', 'case': snapshot_row(case), 'review': snapshot_row(review),
        'prior_events': [snapshot_row(e) for e in events], 'evidence': snapshot_row(evidence),
        'document': evidence.source_snapshot, 'final_settlement': settlement, 'payload': payload,
    })
    hypothetical = RecoveryEvent(max((x.id for x in events), default=0)+1, 'annual_transfer',
                                 occurred, facts.principal, facts.penalty, source_hash(body))
    prior = tuple(RecoveryEvent(e.id, e.kind, e.occurred_on, e.principal_amount, e.penalty_amount,
                                e.source_sha256, e.reverses_id) for e in events)
    position(debt, prior + (hypothetical,), as_of=occurred)
    async with db.begin_nested():
        row = Event(company_id=company_id, employee_id=case.employee_id, case_id=case.id,
                    kind='annual_transfer', occurred_on=occurred, principal_amount=facts.principal,
                    penalty_amount=facts.penalty, evidence_id=evidence.id, journal_entry_id=None,
                    source_snapshot=body, source_sha256=source_hash(body), request_key=data.request_key,
                    fingerprint=fingerprint, created_by=actor_id)
        db.add(row)
        await db.flush()
    return row

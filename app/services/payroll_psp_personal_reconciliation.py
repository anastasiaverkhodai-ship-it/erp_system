"""Reconcile employee receipts to a single annual liability, without settlement.

This read model never posts a journal or marks a debt paid. Neither the
declaration nor the taxpayer's receipt is a bank payment by the employer.
All monetary facts come from independently reviewed native documents and
company financial records. Do not select only some of the available receipts.
"""
from collections import Counter
from decimal import Decimal as D
from unicodedata import category, normalize

from sqlalchemy import select, text

from app.models.company import Company
from app.models.employee import Employee
from app.models.journal_entry import JournalEntry
from app.models.journal_entry_line import JournalEntryLine
from app.models.payroll_psp import PayrollPSPDocument as Document
from app.models.payroll_psp_recovery import PayrollPSPRecoveryEvidence as Evidence
from app.models.payroll_advance_tax_remittance import PayrollAdvanceTaxRemittance as AdvanceTax
from app.models.payroll_tax_remittance import PayrollTaxRemittance as Tax
from app.services.accounting_account_role_resolver import resolve_company_account_roles
from app.services.payroll_tax_balance_service import payroll_tax_balances
from app.services.payroll_psp_recovery_plan import RecoveryError, money, identity, day
from app.services.payroll_psp_recovery_service import recovery_position
from app.services.payroll_psp_recovery_source import verified_evidence
from app.services.payroll_tax_policy_correction_source import canonical, snapshot_row, source_hash
from app.services.payroll_tax_remittance_service import ROLES, recognized_tax, remittance_commitment


def _reference(value):
    # Only for collision detection. Keep the source, fingerprint and exact declaration
    # match intact. Strip formatting before composition (e.g. a zero-width space
    # between a letter and its combining mark must not hide a second use).
    visible = ''.join(ch for ch in (value or '') if category(ch) != 'Cf')
    return ''.join(normalize('NFKC', visible).casefold().split())


async def _annual(db, case, events, state, as_of):
    active = [event for event in events if event.id in state.active_event_ids and event.kind == 'annual_transfer']
    if len(active) != 1:
        raise RecoveryError('A single active annual declaration is required')
    event = active[0]
    evidence, facts, document = await verified_evidence(
        db, company_id=case.company_id, employee_id=case.employee_id,
        evidence_id=event.evidence_id, kind='annual_declaration')
    source = event.source_snapshot
    if (facts.kind != evidence.kind or facts.case_id != case.id or facts.tax_year != 2026
            or source.get('schema') != 'psp-recovery-annual-disclosure-v2'
            or source.get('evidence') != snapshot_row(evidence)
            or source.get('document') != evidence.source_snapshot
            or event.occurred_on != facts.statement_received_on
            or not event.occurred_on <= document.received_on <= as_of
            or (event.principal_amount, event.penalty_amount) != (facts.principal, facts.penalty)
            or (facts.principal, facts.penalty) != (state.principal_outstanding, state.penalty_outstanding)):
        raise RecoveryError('Annual declaration differs from the verified outstanding amounts or receipt date')
    if case.kind == 'pcu_169_4_4':
        native = await db.scalar(text('SELECT erp_pspr_final_settlement(:co,:debt,:contract)'),
            dict(co=case.company_id, debt=case.id, contract=facts.termination_contract_id))
        if not native or native != source.get('final_settlement') or facts.penalty:
            raise RecoveryError('Employer-wide final settlement no longer matches the declaration')
    elif case.kind != 'pcu_169_2_4' or facts.termination_contract_id is not None:
        raise RecoveryError('Invalid annual declaration branch')
    return event, facts, dict(evidence_id=evidence.id, document_id=document.id,
                              statement_received_on=facts.statement_received_on,
                              issued_on=document.issued_on, received_on=document.received_on)


async def _receipts(db, case, annual, as_of):
    # Detect cross-case reuse without disclosing any other employee's evidence.
    records = (await db.execute(select(
        Evidence.id, Evidence.facts['case_id'].astext, Evidence.facts['actual_budget_payment_reference'].astext,
        Document.content_sha256, Document.archive_reference, Document.existing_tax_evidence_id
    ).join(Document, (Document.company_id == Evidence.company_id) & (Document.id == Evidence.document_id))
      .where(Evidence.company_id == case.company_id, Evidence.kind == 'personal_repayment',
             Document.received_on <= as_of).order_by(Evidence.id))).all()
    # Missing identifiers are errors only for the case under review.
    references = Counter(key for row in records if (key := _reference(row[2])))
    documents = Counter(tuple(row[3:]) for row in records)
    receipts = []
    used = set()
    for row in records:
        if row[1] != str(case.id):
            continue
        evidence, facts, document = await verified_evidence(
            db, company_id=case.company_id, employee_id=case.employee_id,
            evidence_id=row[0], kind='personal_repayment')
        if (facts.kind != evidence.kind or facts.case_id != case.id
                or facts.accepted_annual_declaration_reference != annual.declaration_reference):
            raise RecoveryError('Personal receipt must identify the active declaration and exact case')
        if not annual.statement_received_on <= facts.paid_on <= document.issued_on <= document.received_on <= as_of:
            raise RecoveryError('Personal receipt chronology cannot substantiate this annual obligation')
        if ((document.valid_from and facts.paid_on < document.valid_from)
                or (document.valid_to and facts.paid_on > document.valid_to)):
            raise RecoveryError('Personal payment is outside its documentary validity')
        if facts.principal + facts.penalty <= 0:
            raise RecoveryError('A positive actual taxpayer payment is required')
        ref = _reference(facts.actual_budget_payment_reference)
        if not ref:
            raise RecoveryError('A nonempty actual payment reference is required')
        if ref == _reference(annual.declaration_reference):
            raise RecoveryError('A declaration number cannot replace the actual payment reference')
        if references[ref] != 1 or documents[tuple(row[3:])] != 1:
            raise RecoveryError('Duplicate personal transaction or document requires separate attribution')
        used.add(ref)
        receipts.append(dict(evidence_id=evidence.id, document_id=document.id, source_sha256=evidence.source_sha256,
                             fingerprint=evidence.fingerprint, paid_on=facts.paid_on, issued_on=document.issued_on,
                             received_on=document.received_on, principal=facts.principal,
                             penalty=facts.penalty))
    if not receipts:
        raise RecoveryError('No independently verified personal receipts available on this date')
    for model in (Tax, AdvanceTax):
        rows = await db.stream(select(model.document_reference, model.budget_payment_reference)
                               .where(model.company_id == case.company_id))
        try:
            async for doc_ref, payment_ref in rows:
                if used.intersection((_reference(doc_ref), _reference(payment_ref))):
                    raise RecoveryError('A company remittance cannot also prove a personal payment')
        finally:
            await rows.close()
    return sorted(receipts, key=lambda x: (x['paid_on'], x['evidence_id']))


async def _receivable(db, case, review, events, state):
    expected = {review.recognition_journal_id: case.principal_amount + case.penalty_amount}
    for event in events:
        if event.kind == 'withholding' and event.id in state.active_event_ids:
            expected[event.journal_entry_id] = -(event.principal_amount + event.penalty_amount)
    rows = (await db.execute(select(JournalEntry.id, JournalEntryLine.debit, JournalEntryLine.credit)
        .join(JournalEntryLine, JournalEntryLine.journal_entry_id == JournalEntry.id)
        .where(JournalEntry.company_id == case.company_id, JournalEntry.id.in_(expected),
               JournalEntryLine.account_id == review.employee_receivable_account_id))).all()
    if (len(rows) != len(expected) or {i: debit-credit for i, debit, credit in rows} != expected
            or sum(expected.values()) != state.principal_outstanding + state.penalty_outstanding):
        raise RecoveryError('Employee receivable does not reconcile to the reviewed recognition and collections')
    return [dict(journal_id=i, debit_minus_credit=delta) for i, delta in sorted(expected.items())]


async def _pit_sources(db, case, first_payment, as_of):
    """Retain signed PIT changes. Never assign a partial receipt to a month by priority."""
    accounts = await resolve_company_account_roles(db, company_id=case.company_id, roles=tuple(ROLES.values()))
    balances = await payroll_tax_balances(db, company_id=case.company_id, as_of=as_of)
    native = {row['payroll_calculation_id']: row for row in balances['rows']
              if row['employee_id'] == case.employee_id and row['component'] == 'personal_income_tax'}
    result = []
    for member in case.source_snapshot['members']:
        for revision in member['revisions']:
            before = money(D(revision['original_financial']['personal_income_tax']))
            after = money(D(revision['replacement_financial']['personal_income_tax']))
            params = dict(company_id=case.company_id, calculation_id=revision['replacement_calculation_id'],
                          component='personal_income_tax')
            # The existing recognized_tax service requires a strictly positive
            # payable. Zero PIT figures are already checked by the case replay.
            if after and after != await recognized_tax(db, **params, payment_date=first_payment, accounts=accounts):
                raise RecoveryError('Recognized PIT differs from the reviewed correction')
            # Capacity is checked from the first personal payment onward,
            # including subsequent employer commitments and advance taxes.
            peak = await remittance_commitment(db, **params, from_date=first_payment)
            balance = native.get(params['calculation_id'])
            if balance is None or balance['accrued_amount'] != after or balance['paid_amount'] > peak:
                raise RecoveryError('Dated tax balance does not match the recognized correction')
            if peak < 0 or peak > after:
                raise RecoveryError('Employer PIT commitments exceed the recognized correction')
            result.append(dict(revision_id=revision['id'], payroll_period_id=member['request']['payroll_period_id'],
                               calculation_id=params['calculation_id'], original_pit=before, corrected_pit=after,
                               delta=after-before, employer_pit_peak=peak,
                               employer_pit_as_of=balance['paid_amount'],
                               employer_ledger_outstanding=balance['outstanding_amount']))
    if (len({x['calculation_id'] for x in result}) != len(result)
            or sum(x['delta'] for x in result) != case.principal_amount):
        raise RecoveryError('The complete PIT correction set does not reconcile to the reviewed principal')
    return result


def _attribute(sources, *, principal, withheld):
    positive = [x for x in sources if x['delta'] > 0]
    if principal < 0 or withheld < 0 or principal + withheld > sum(x['delta'] for x in sources):
        raise RecoveryError('Personal principal exceeds the net correction after salary withholding')
    if principal == 0:
        return 'PENALTY_ONLY'
    if any(x['delta'] < 0 for x in sources):
        return 'SIGNED_ALLOCATION_REQUIRED'
    # A partial receipt cannot be used to hide a conflicting remittance in
    # another period by returning an unresolved split before checking the sum.
    if sum(max(D(0), x['employer_pit_peak'] - x['original_pit']) for x in positive) > withheld:
        raise RecoveryError('Personal payment overlaps employer PIT remittance or reserved liability')
    if len(positive) == 1:
        portions = [principal]
    elif withheld == 0 and principal == sum(x['delta'] for x in positive):
        portions = [x['delta'] for x in positive]
    else:
        return 'PER_REVISION_ALLOCATION_REQUIRED'
    for row, portion in zip(positive, portions, strict=True):
        if row['employer_pit_peak'] + portion > row['corrected_pit']:
            raise RecoveryError('Personal payment overlaps employer PIT remittance or reserved liability')
        row['documented_personal_principal'] = portion
    return 'EXACT_PRINCIPAL'


async def reconcile_personal_repayment(db, *, company_id, case_id, as_of):
    """Read from the same company-serialized financial sources as the writers."""
    identity(company_id)
    identity(case_id)
    day(as_of)
    # Same shared lock as payroll_tax_balances. Payroll writers take it exclusively.
    if await db.scalar(select(Company.id).where(Company.id == company_id).with_for_update(read=True)) is None:
        raise RecoveryError('Company not found')
    case, review, _, events, state = await recovery_position(
        db, company_id=company_id, case_id=case_id, as_of=as_of)
    taxpayer = await db.scalar(select(Employee.tax_number).where(
        Employee.company_id == company_id, Employee.id == case.employee_id))
    if not (taxpayer or '').strip():
        raise RecoveryError('Actual native taxpayer identity is required')
    transfer, annual, declaration = await _annual(db, case, events, state, as_of)
    receipts = await _receipts(db, case, annual, as_of)
    principal = sum(r['principal'] for r in receipts)
    penalty = sum(r['penalty'] for r in receipts)
    if principal > annual.principal or penalty > annual.penalty:
        raise RecoveryError('Personal receipts exceed the declared principal or penalty')
    journals = await _receivable(db, case, review, events, state)
    sources = await _pit_sources(db, case, receipts[0]['paid_on'], as_of)
    allocation = _attribute(sources, principal=principal, withheld=state.principal_collected)
    body = canonical(dict(
        schema='personal-repayment-reconciliation-v1', company_id=company_id, case_id=case_id,
        employee_id=case.employee_id, as_of=as_of, tax_year=annual.tax_year, branch=case.kind,
        case_source_sha256=case.source_sha256, review_id=review.id, annual_event_id=transfer.id,
        annual_source_sha256=transfer.source_sha256, declaration=declaration, receipts=receipts, pit_sources=sources,
        # A paid_on fact has no typed evidence of the tax authority's final
        # appropriation or of a credit date for this specific annual liability.
        budget_allocation='UNVERIFIED', budget_credit_on=None,
        employee_receivable_journals=journals, principal_attribution=allocation,
        ledger_outstanding=dict(principal=state.principal_outstanding, penalty=state.penalty_outstanding),
        personal_receipts=dict(principal=principal, penalty=penalty),
        undocumented_remainder=dict(principal=annual.principal-principal, penalty=annual.penalty-penalty),
        financial_application='BLOCKED', employer_bank_posting=False, restores_psp=False,
    ))
    return dict(body, reconciliation_sha256=source_hash(body))

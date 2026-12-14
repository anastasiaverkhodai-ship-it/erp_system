"""Compare a private budget statement to ERP sources. No recognition or reservation.

The submitted breakdown is a transcription for a human reviewer. Matching an
uploaded file digest does not authenticate its contents or prove absence of
a refund. A matching result must never become authorization to book a payment.
"""
from collections import defaultdict
from decimal import Decimal as D

from sqlalchemy import select

from app.models.employee import Employee
from app.models.payroll_psp import PayrollPSPDocument as Document
from app.models.payroll_psp_recovery import PayrollPSPRecoveryEvidence as Evidence
from app.schemas.payroll_psp_budget_comparison import BudgetComparison
from app.services.payroll_psp_personal_reconciliation import _reference, reconcile_personal_repayment
from app.services.payroll_psp_proof import document_manifest_entry
from app.services.payroll_psp_recovery_plan import RecoveryError
from app.services.payroll_psp_recovery_source import verified_evidence
from app.services.payroll_tax_policy_correction_source import canonical, source_hash


def allocate_principal(sources, receipts, credits):
    """Match explicit shares to named corrections without assigning a priority."""
    expected = {r['evidence_id']: r for r in receipts}
    if len(credits) != len(expected) or {c.evidence_id for c in credits} != set(expected):
        raise RecoveryError('Each retained receipt must have exactly one corresponding credit')
    by_revision = {r['revision_id']: r for r in sources}
    if len(by_revision) != len(sources) or any(D(r['delta']) < 0 for r in sources):
        raise RecoveryError('Signed or ambiguous corrections need separate allocation review')
    entries, amounts = set(), defaultdict(D)
    for credit in credits:
        key = _reference(credit.operation_reference)
        if not key or key in entries:
            raise RecoveryError('Missing or repeated budget operation')
        entries.add(key)
        receipt = expected[credit.evidence_id]
        if (D(credit.principal), D(credit.penalty)) != (D(receipt['principal']), D(receipt['penalty'])):
            raise RecoveryError('Credit principal and penalty must equal the corresponding receipt')
        if (len({item.revision_id for item in credit.shares}) != len(credit.shares)
                or sum((D(item.principal) for item in credit.shares), D(0)) != D(credit.principal)):
            raise RecoveryError('Each principal share must be unique and fully reconciled')
        for part in credit.shares:
            if part.revision_id not in by_revision or D(part.principal) <= 0:
                raise RecoveryError('Positive principal and a revision of this case required')
            amounts[part.revision_id] += D(part.principal)
    result = []
    for identifier, source in sorted(by_revision.items()):
        principal = amounts[identifier]
        if (principal > D(source['delta'])
                or (principal and principal + D(source['employer_pit_peak']) > D(source['corrected_pit']))):
            raise RecoveryError('Personal allocation exceeds the correction or overlaps employer payments')
        result.append(dict(revision_id=identifier, payroll_period_id=source['payroll_period_id'],
                           principal=principal, employer_ledger_outstanding=source['employer_ledger_outstanding']))
    return result


async def compare_budget_credits(db, *, company_id, case_id, as_of, data: BudgetComparison):
    """Rebuild the digest under the same company read lock as the receipt report."""
    report = await reconcile_personal_repayment(db, company_id=company_id, case_id=case_id, as_of=as_of)
    if report['reconciliation_sha256'] != data.reconciliation_sha256:
        raise RecoveryError('Personal reconciliation changed or belongs to another scope')
    sources = report['pit_sources']
    if (len(sources) > 1 and sum(D(x['delta']) for x in sources) != D(report['ledger_outstanding']['principal'])):
        raise RecoveryError('Prior salary withholding requires verified per-period attribution')
    allocations = allocate_principal(sources, report['receipts'], data.credits)
    employee = report['employee_id']
    taxpayer = await db.scalar(select(Employee.tax_number).where(
        Employee.company_id == company_id, Employee.id == employee))
    originals = set((await db.scalars(select(Document.content_sha256).join(
        Evidence, (Evidence.company_id == Document.company_id) & (Evidence.document_id == Document.id)
    ).where(Evidence.company_id == company_id, Evidence.kind.in_(('personal_repayment', 'annual_declaration')),
            Document.received_on <= as_of, Document.content_sha256.is_not(None)))).all())
    matched, statements = [], {}
    for credit in sorted(data.credits, key=lambda x: x.evidence_id):
        _, facts, _ = await verified_evidence(db, company_id=company_id, employee_id=employee,
                                             evidence_id=credit.evidence_id, kind='personal_repayment')
        if (credit.taxpayer_identity != taxpayer or credit.payment_reference != facts.actual_budget_payment_reference
                or credit.declaration_reference != facts.accepted_annual_declaration_reference):
            raise RecoveryError('Taxpayer, declaration or receipt identity mismatch')
        if credit.document_id not in statements:
            document = await db.scalar(select(Document).where(
                Document.id == credit.document_id, Document.company_id == company_id,
                Document.employee_id == employee, Document.document_kind == 'psp_personal_repayment',
                Document.subject_key == 'employee', Document.source_kind == 'uploaded_copy'))
            if document is None or document.content_sha256 in originals:
                raise RecoveryError('Separate uploaded budget evidence required for this employee')
            document_manifest_entry(document)
            statements[credit.document_id] = document
        proof = statements[credit.document_id]
        if (credit.document_sha256 != proof.content_sha256 or credit.credit_year != credit.credited_on.year
                or not facts.paid_on <= credit.credited_on <= proof.issued_on <= proof.received_on <= as_of
                or (proof.valid_from and credit.credited_on < proof.valid_from)
                or (proof.valid_to and credit.credited_on > proof.valid_to)):
            raise RecoveryError('Budget document, coverage or credit dates do not reconcile')
        matched.append(dict(evidence_id=credit.evidence_id, document_id=proof.id,
                            document_sha256=proof.content_sha256, credited_on=credit.credited_on,
                            principal=D(credit.principal), penalty=D(credit.penalty),
                            shares=[dict(revision_id=x.revision_id, principal=D(x.principal))
                                    for x in sorted(credit.shares, key=lambda item: item.revision_id)]))
    body = canonical(dict(schema='psp-budget-comparison-v1', company_id=company_id, case_id=case_id,
        as_of=as_of, tax_year=report['tax_year'], reconciliation_sha256=report['reconciliation_sha256'],
        input_sha256=source_hash(data.model_dump(mode='json')), status='MATCHED_PENDING_REVIEW',
        credits=matched, by_revision=allocations, ledger_outstanding=report['ledger_outstanding'],
        documented=report['personal_receipts'], undocumented_remainder=report['undocumented_remainder'],
        budget_allocation='UNVERIFIED', financial_application='BLOCKED',
        employer_bank_posting=False, restores_psp=False))
    return dict(body, comparison_sha256=source_hash(body))

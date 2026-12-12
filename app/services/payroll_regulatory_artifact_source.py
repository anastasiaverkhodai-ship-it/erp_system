"""Full stored company payroll scope -> existing source-bound 4DF renderer.

This proves native payroll coverage, never the absence of other company tax
activities. Header authority, legal income codes and the 59 other section cells
remain explicit dependencies. No supplied amounts or peer subsets are accepted.
"""
from collections import defaultdict
from calendar import monthrange
from copy import deepcopy
from datetime import date
from decimal import Decimal as D
from sqlalchemy import select, or_
from sqlalchemy.orm import selectinload, aliased
from app.models.company import Company
from app.models.employee import Employee
from app.models.employment_contract import EmploymentContract
from app.models.employment_event import EmploymentEvent
from app.models.payroll import PayrollPeriod, PayrollCalculation, PayrollCalculationLine
from app.models.payroll_psp import PayrollPSPMonthlyDecision
from app.models.journal_entry import JournalEntry
from app.models.payroll_tax_remittance import PayrollTaxRemittance as Remittance, PayrollTaxRemittanceLine as RemitLine
from app.models.payroll_advance_tax_remittance import PayrollAdvanceTaxRemittance
from app.models.bank_account import BankAccount
from app.models.account import Account
from app.services.payroll_regulatory_readiness_service import payroll_regulatory_readiness
from app.services.payroll_regulatory_persisted_source_verifier import verify_persisted_payroll_sources
from app.services.payroll_regulatory_source_reconciliation import reconcile_regulatory_sources
from app.services.payroll_regulatory_4df_persisted_identity import attach_persisted_4df_taxpayer_identities
from app.services.payroll_regulatory_native_psp_4df import load_native_4df_psp_proof
from app.services.payroll_regulatory_4df_paid_income_bridge import load_native_4df_gross_paid
from app.services.payroll_regulatory_4df_native_projection import project_native_4df
from app.services.payroll_regulatory_payment_evidence import active_posted_journal_query
from app.services.payroll_sick_financial_sources import sick_settlement_chain
from app.services.payroll_revision_service import current_calculation_filter
from app.services.payroll_tax_policy_correction_source import canonical, source_hash, snapshot_row


class RegulatoryArtifactError(ValueError):
    pass


class RegulatoryArtifactNotFound(RegulatoryArtifactError):
    pass


def require_period(period):
    if (period.status != 'finalized' or period.start_date.day != 1
            or period.end_date != date(period.start_date.year, period.start_date.month,
                monthrange(period.start_date.year, period.start_date.month)[1])
            or period.year != period.start_date.year or period.month != period.start_date.month
            or period.start_date < date(2026, 7, 1)):
        raise RegulatoryArtifactError('A finalized complete calendar month, July 2026 or later, is required')


async def _remittances(db, company_id, period, owners):
    """Retain real bank-payment dates separately from unapproved budget dates."""
    totals = {employee: {'pit_remitted': D(0), 'levy_remitted': D(0)} for employee in set(owners.values())}
    evidence = []
    for advance, journal in (await db.execute(select(PayrollAdvanceTaxRemittance, JournalEntry)
            .join(JournalEntry, (JournalEntry.company_id == PayrollAdvanceTaxRemittance.company_id)
                & (JournalEntry.id == PayrollAdvanceTaxRemittance.journal_entry_id)).where(
                PayrollAdvanceTaxRemittance.company_id == company_id,
                PayrollAdvanceTaxRemittance.component.in_(('personal_income_tax','military_levy')),
                JournalEntry.entry_date.between(period.start_date, period.end_date)))).all():
        if await db.scalar(active_posted_journal_query(company_id=company_id, journal_entry_id=journal.id)):
            raise RegulatoryArtifactError('Advance tax remittance requires its dedicated source allocation')
    rows = (await db.execute(select(Remittance, JournalEntry).join(JournalEntry,
        (JournalEntry.company_id == Remittance.company_id) & (JournalEntry.id == Remittance.journal_entry_id))
        .where(Remittance.company_id == company_id, Remittance.component.in_(('personal_income_tax','military_levy')),
            JournalEntry.entry_date.between(period.start_date, period.end_date))
        .options(selectinload(JournalEntry.lines)).order_by(Remittance.id))).all()
    for remit, journal in rows:
        if not await db.scalar(active_posted_journal_query(company_id=company_id, journal_entry_id=journal.id)):
            continue
        lines = list((await db.scalars(select(RemitLine).where(RemitLine.company_id == company_id,
            RemitLine.remittance_id == remit.id).order_by(RemitLine.id))).all())
        if (not lines or sum((line.amount for line in lines), D(0)) != remit.amount
                or any(line.payroll_calculation_id not in owners or line.amount <= 0 for line in lines)):
            raise RegulatoryArtifactError('Unprojected or unreconciled company-month tax remittance')
        bank = await db.scalar(select(BankAccount).where(BankAccount.company_id == company_id,
            BankAccount.id == remit.bank_account_id))
        if bank is None or bank.currency_code != 'UAH':
            raise RegulatoryArtifactError('Retained UAH tax payment bank source required')
        from app.services.accounting_account_roles import AccountingAccountRole as Role
        from app.services.accounting_account_role_resolver import resolve_company_account_roles
        role = Role.PAYROLL_PIT_PAYABLE if remit.component == 'personal_income_tax' else Role.PAYROLL_MILITARY_LEVY_PAYABLE
        roles = await resolve_company_account_roles(db, company_id=company_id, roles=(role,))
        liability = roles[role].id
        debit = credit = D(0)
        for entry in journal.lines:
            if entry.account_id == liability and entry.credit == 0:
                debit += entry.debit
            elif entry.account_id == bank.accounting_account_id and entry.debit == 0:
                credit += entry.credit
            elif entry.debit or entry.credit:
                raise RegulatoryArtifactError('Unrelated tax payment accounting line')
        if (debit != remit.amount or credit != remit.amount or not remit.document_reference
                or not remit.budget_payment_reference):
            raise RegulatoryArtifactError('Tax allocations do not reconcile to bank source')
        key = 'pit_remitted' if remit.component == 'personal_income_tax' else 'levy_remitted'
        for line in lines:
            totals[owners[line.payroll_calculation_id]][key] += line.amount
        evidence.append(dict(remittance=snapshot_row(remit), allocations=[snapshot_row(line) for line in lines],
            journal=snapshot_row(journal), journal_lines=[snapshot_row(line) for line in sorted(journal.lines,key=lambda line:line.id)],
            actual_bank_payment_date=journal.entry_date.isoformat(), budget_receipt_date=None,
            reporting_period_rule='BANK_DATE_CANDIDATE_PENDING_NORMATIVE_REVIEW'))
    return totals, evidence


async def capture_regulatory_artifact_source(db, *, company_id, payroll_period_id, data):
    company = await db.get(Company, company_id, populate_existing=True)
    period = await db.scalar(select(PayrollPeriod).where(PayrollPeriod.company_id == company_id,
        PayrollPeriod.id == payroll_period_id).execution_options(populate_existing=True))
    if company is None or period is None:
        raise RegulatoryArtifactNotFound('Company payroll period not found')
    require_period(period)
    month = period.start_date.isoformat()[:7]
    if data.header.filing_date < period.end_date:
        raise RegulatoryArtifactError('Internal complete-month artifact cannot predate month end')
    readiness = await payroll_regulatory_readiness(db, company_id=company_id,
        payroll_period_id=period.id, report_kind='4df')
    await verify_persisted_payroll_sources(db, company_id=company_id,
        payroll_period_id=period.id, readiness=readiness)
    totals = reconcile_regulatory_sources(readiness)
    sources = readiness['calculation_sources']
    if not sources or totals.source_count != len(sources) or any(row['issues'] for row in sources):
        raise RegulatoryArtifactError('Complete nonempty retained statutory sources required')
    contracts = list((await db.scalars(select(EmploymentContract).where(EmploymentContract.company_id == company_id,
        EmploymentContract.status != 'cancelled', EmploymentContract.start_date <= period.end_date,
        or_(EmploymentContract.end_date.is_(None), EmploymentContract.end_date >= period.start_date))
        .order_by(EmploymentContract.id).execution_options(populate_existing=True))).all())
    calculations = list((await db.scalars(select(PayrollCalculation).where(PayrollCalculation.company_id == company_id,
        PayrollCalculation.payroll_period_id == period.id, current_calculation_filter()).order_by(PayrollCalculation.id)
        .execution_options(populate_existing=True))).all())
    if (not contracts or len(calculations) != len(contracts)
            or {row.employment_contract_id for row in calculations} != {row.id for row in contracts}
            or sorted(row.id for row in calculations) != sorted(row['payroll_calculation_id'] for row in sources)
            or any(row.contract_type not in {'standard','employment'} or row.employment_kind not in
                {'primary','internal_secondary','external_secondary'} for row in contracts)):
        raise RegulatoryArtifactError('Artifact must cover every classified company contract and current payroll calculation')
    by_contract = {row.id: row for row in contracts}
    by_employee = defaultdict(list)
    owners, lineage, earning_sources = {}, {}, []
    for calculation in calculations:
        employee = by_contract[calculation.employment_contract_id].employee_id
        by_employee[employee].append(calculation.id)
        chain = await sick_settlement_chain(db, company_id=company_id, calculation_id=calculation.id)
        lineage[str(calculation.id)] = list(chain)
        for identifier in chain:
            if identifier in owners:
                raise RegulatoryArtifactError('Overlapping financial carry-forward lineage')
            owners[identifier] = employee
        lines = list((await db.scalars(select(PayrollCalculationLine).where(PayrollCalculationLine.company_id == company_id,
            PayrollCalculationLine.payroll_calculation_id == calculation.id).order_by(PayrollCalculationLine.line_no))).all())
        if (not lines or sum((line.amount for line in lines),D(0)) != calculation.gross_amount
                or any(line.line_type not in {'salary','supplement','minimum_wage','leave_compensation','manual_adjustment','vacation_pay','sick_pay'} for line in lines)):
            raise RegulatoryArtifactError('All earnings need supported source-specific income classification; none may be omitted')
        # The retained native PSP snapshot establishes salary source classification.
        # It is never rerun against current entitlement facts here.
        earning_sources.extend(snapshot_row(line) for line in lines)
    proofs, groups, employment_events, income_bindings = [], [], [], []
    remitted, remit_proof = await _remittances(db, company_id, period, owners)
    reverse = aliased(EmploymentEvent)
    for employee, ids in sorted(by_employee.items()):
        proof = await load_native_4df_psp_proof(db, company_id=company_id, employee_id=employee,
            payroll_period_id=period.id, income_month=month, calculation_ids=ids)
        native = await db.get(PayrollPSPMonthlyDecision, proof['decision_id'], populate_existing=True)
        from app.services.payroll_regulatory_income_source_binding import verify_native_4df_income_bindings
        try:
            income_bindings.extend(await verify_native_4df_income_bindings(db,company_id=company_id,
                period=period,calculations=[row for row in calculations if row.id in ids],decision=native))
        except ValueError as exc:
            raise RegulatoryArtifactError('Native source-specific income classification is incomplete or inconsistent') from exc
        proofs.append(proof)
        current = [row for row in sources if row['employee_id'] == employee]
        levies = sum((D(line['amount']) for row in current for line in row['components']
            if line['component'] == 'military_levy'),D(0))
        groups.append(dict(status='REVIEW_ONLY_NOT_FOR_FILING',statutory_approved=False,company_id=company_id,payroll_period_id=period.id,employee_id=employee,
            income_month=month,payroll_calculation_ids=ids,reviewed_category_code='101',
            gross_accrued=proof['gross_accrued'],pit_accrued=proof['pit_accrued'],levy_accrued=format(levies,'.2f'),
            **{key:format(value,'.2f') for key,value in remitted[employee].items()},
            source_fingerprint=source_hash(dict(sources=current,proof=proof,remittances=remit_proof))))
        own_contracts = [row for row in contracts if row.employee_id == employee]
        events = list((await db.scalars(select(EmploymentEvent).where(EmploymentEvent.company_id == company_id,
            EmploymentEvent.employment_contract_id.in_([row.id for row in own_contracts]),
            EmploymentEvent.event_type.in_(('hire','termination')),
            EmploymentEvent.effective_date.between(period.start_date,period.end_date),
            ~select(reverse.id).where(reverse.company_id == company_id,
                reverse.reversal_of_id == EmploymentEvent.id).exists()).order_by(EmploymentEvent.id))).all())
        # Multiple employment episodes need separate physical rows; never flatten.
        hires = [event for event in events if event.event_type == 'hire']
        ends = [event for event in events if event.event_type == 'termination']
        for name, kind, expected_dates in [('hire','hire',[row.start_date for row in own_contracts
                    if period.start_date <= row.start_date <= period.end_date]),
                ('termination','termination',[row.end_date for row in own_contracts if row.end_date is not None
                    and period.start_date <= row.end_date <= period.end_date])]:
            actual = [event for event in events if event.event_type == kind]
            if sorted(event.effective_date for event in actual) != sorted(expected_dates) or len(actual)>1:
                raise RegulatoryArtifactError('Native employment dates require complete unambiguous event projection')
        employment_events.extend(snapshot_row(row) for row in events)
    identities = await attach_persisted_4df_taxpayer_identities(db,company_id=company_id,
        financial_groups=groups,calculation_sources=sources,review_ids_by_employee=data.identity_review_ids)
    from app.models.payroll_taxpayer_identity_review import PayrollTaxpayerIdentityReview
    identity_records = list((await db.scalars(select(PayrollTaxpayerIdentityReview).where(
        PayrollTaxpayerIdentityReview.company_id == company_id,
        PayrollTaxpayerIdentityReview.id.in_(data.identity_review_ids.values()))
        .order_by(PayrollTaxpayerIdentityReview.id).execution_options(populate_existing=True))).all())
    paid_members = {employee:sorted(identifier for identifier,owner in owners.items() if owner == employee)
        for employee in by_employee}
    paid = await load_native_4df_gross_paid(db,company_id=company_id,reporting_month=month,
        calculation_ids_by_employee=paid_members)
    payments = {employee:dict(income_month=month,gross_paid=paid['totals'][employee],
        source_references=['payroll_paid_income:'+str(row['snapshot_id']) for row in paid['employee_sources'][employee]]
            or ['native_complete_paid_income_month:'+paid['allocation_digest']],source_fingerprint=paid['source_sha256'])
        for employee in by_employee}
    packet = project_native_4df(company_id=company_id,payroll_period_id=period.id,income_month=month,
        financial_groups=identities,psp_proofs=proofs,gross_payment_candidates=payments)
    for row in packet['rows']:
        employee = row['employee_id']
        row['provenance']['native_gross_payment_source'] = paid['employee_sources'][employee]
        row['provenance']['gross_payment_source_status'] = 'NATIVE_FINANCIAL_ATTRIBUTION_VERIFIED'
        own_ids = {contract.id for contract in contracts if contract.employee_id == employee}
        events = [event for event in employment_events if event['employment_contract_id'] in own_ids]
        if row['role'] == 'financial':
            for event in events:
                row['values']['hire_date' if event['event_type']=='hire' else 'termination_date'] = event['effective_date']
            row['provenance']['native_employment_event_ids'] = [event['id'] for event in events]
    packet['unresolved_dependencies'] = sorted((set(packet['unresolved_dependencies'])
        - {'PERSISTED_GROSS_PAYMENT_SOURCE_BINDING'}) | {'BUDGET_REMITTANCE_PERIOD_RULE_REVIEW',
        'NONPAYROLL_COMPANY_ACTIVITY_SCOPE_REVIEW','COMPANY_LEGAL_IDENTITY_REVIEW','HEADER_AUTHORITY_REVIEW'})
    packet['verified_financial_sources'] = {'GROSS_PAID_NATIVE_ATTRIBUTION':paid['source_sha256']}
    packet['packet_sha256'] = source_hash({key:value for key,value in packet.items() if key!='packet_sha256'})
    declared = data.header.model_dump(mode='json',exclude_none=True)
    reference = declared.pop('source_reference')
    header = dict(declared,company_name=company.name,company_tax_number=company.edrpou,
        employment_count=len(by_employee),civil_contract_count=0)
    provenance = {key:dict(status='OPERATOR_DECLARATION_PENDING_AUTHORITY',source_reference=reference) for key in declared}
    provenance.update(company_name=dict(status='NATIVE_COMPANY_SNAPSHOT',company_id=company_id),
        company_tax_number=dict(status='NATIVE_COMPANY_SNAPSHOT',company_id=company_id),
        employment_count=dict(status='NATIVE_CLASSIFIED_PAYROLL_EMPLOYEE_COUNT',employee_ids=sorted(by_employee)),
        civil_contract_count=dict(status='ZERO_WITHIN_SUPPORTED_STANDARD_PAYROLL_SCOPE_ONLY'))
    provenance['tax_office_code'] = dict(status='OPERATOR_DECLARATION_PENDING_AUTHORITY',source_reference=reference)
    source = canonical(dict(schema='payroll-regulatory-artifact-source-v1',company_id=company_id,
        payroll_period_id=period.id,report_kind='4df',reporting_month=month,
        period=dict(id=period.id,start_date=period.start_date,end_date=period.end_date,status=period.status),
        company=dict(id=company.id,name=company.name,edrpou=company.edrpou),
        calculation_ids=sorted(row.id for row in calculations),contract_ids=sorted(by_contract),employee_ids=sorted(by_employee),
        calculations=[snapshot_row(row) for row in calculations],contracts=[snapshot_row(row) for row in contracts],
        earning_lines=earning_sources,readiness_sources=sources,psp_proofs=proofs,
        income_binding_contract="payroll-regulatory-income-binding-v1",income_classification_bindings=income_bindings,
        identity_reviews=[snapshot_row(row) for row in identity_records],financial_groups=identities,
        financial_lineage=lineage,paid_income=paid,tax_remittances=remit_proof,employment_events=employment_events,
        header=header,header_provenance=provenance,original_packet=packet,
        membership='COMPLETE_STORED_COMPANY_PAYROLL_MONTH',official_generation='BLOCKED',statutory_mapping_approved=False))
    return source

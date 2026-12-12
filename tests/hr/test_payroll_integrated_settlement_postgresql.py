"""13.11–13.13. Synthetic employer + insurer funding, tax correction and full unwind.

The existing fixture seeds frozen payroll inputs and calculation lines. Reviewed
sick pay, statutory calculation, journals, tax allocations, bank disbursements,
paid-income snapshots and all reversals go through the application services.
"""
from collections import Counter, defaultdict
from datetime import date
from decimal import Decimal as D
import os

import pytest
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession

from test_employee_foundation import employee_engine
from test_payroll_insurance_funding import setup, receipt, request as funding_request
from test_payroll_tax_remittance import payment, request as tax_request

from app.models.account import Account
from app.models.accounting_period import AccountingPeriod
from app.models.bank_account import BankAccount
from app.models.employee import Employee
from app.models.journal_entry import JournalEntry as Journal
from app.models.journal_entry_line import JournalEntryLine as Line
from app.models.payroll import PayrollCalculation, PayrollCalculationLine, PayrollInput, PayrollInputSalarySlice
from app.models.payroll_disbursement import PayrollDisbursement
from app.models.payroll_insurance_evidence import PayrollInsuranceEvidence
from app.models.payroll_insurance_funding import PayrollInsuranceFunding, PayrollInsuranceFundingLine
from app.models.payroll_paid_income import PayrollPaidIncome
from app.models.payroll_sick_leave import PayrollSickLeaveCalculation, PayrollSickLeaveCalculationSource
from app.models.payroll_statutory import PayrollStatutoryResult, PayrollStatutoryResultLine
from app.models.payroll_tax_remittance import PayrollTaxRemittance, PayrollTaxRemittanceLine
from app.services.account_types import AccountNormalBalance, AccountType
from app.services.accounting_reversal import AccountingReversalError
from app.services.payroll_accounting_service import PayrollAccountingError, reverse_payroll_journal_entry
from app.services.payroll_disbursement_service import (
    PayrollDisbursementSourceStateError, create_payroll_disbursement,
    generate_and_post_payroll_disbursement_journal, reverse_payroll_disbursement_journal,
)
from app.services.payroll_insurance_funding_service import register_insurance_funding, reverse_insurance_funding
from app.services.payroll_paid_income_service import read_paid_income
from app.services.payroll_tax_balance_service import payroll_tax_balances
from app.services.payroll_tax_remittance_service import (
    TaxRemittanceError, register_tax_remittance, reverse_tax_remittance,
)

pytestmark = [pytest.mark.asyncio, pytest.mark.skipif(
    os.getenv("RUN_POSTGRES_E2E") != "1", reason="Disposable PostgreSQL copy required")]
SEP = date(2026, 9, 30)
OCT1, OCT2, OCT3, OCT4, OCT5 = (date(2026, 10, i) for i in range(1, 6))
PIT = "personal_income_tax"
LEVY = "military_levy"
USC = "unified_social_contribution"
ASSESSED = {PIT: D("702"), LEVY: D("195"), USC: D("858")}


async def frozen_records(db, company_id):
    """Use column results to compare database contents across sessions."""
    facts = {}
    for model in (
        PayrollInput, PayrollInputSalarySlice, PayrollCalculation, PayrollCalculationLine,
        PayrollSickLeaveCalculation, PayrollSickLeaveCalculationSource, PayrollInsuranceEvidence,
        PayrollStatutoryResult, PayrollStatutoryResultLine, PayrollPaidIncome,
        PayrollInsuranceFunding, PayrollInsuranceFundingLine, PayrollTaxRemittance, PayrollTaxRemittanceLine,
        PayrollDisbursement,
    ):
        columns = [c for c in model.__table__.columns
                   if not (model is PayrollDisbursement and c.name == "reversed_on")]
        rows = (await db.execute(select(*columns).where(model.company_id == company_id)
                                 .order_by(model.id))).all()
        assert rows, model.__tablename__
        facts[model.__tablename__] = [tuple(row) for row in rows]
    return facts


async def ledger(db, company_id, through):
    rows = (await db.execute(select(Journal.id, Journal.reversal_of_id, Line.account_id,
                                    Line.debit, Line.credit)
        .join(Line, Line.journal_entry_id == Journal.id)
        .where(Journal.company_id == company_id, Journal.entry_date <= through,
               Journal.status.in_(("posted", "reversed"))))).all()
    balances, entries, reversals = Counter(), defaultdict(Counter), {}
    for key, original, account, debit, credit in rows:
        balances[account] += debit - credit
        entries[key][(account, debit, credit)] += 1
        if original is not None:
            assert reversals.setdefault(original, key) == key
    assert entries
    for lines in entries.values():
        assert sum((debit - credit) * n for (_, debit, credit), n in lines.items()) == 0
    for original, key in reversals.items():
        assert entries[key] == Counter({(a, c, d): n for (a, d, c), n in entries[original].items()})
    return balances, dict(entries), reversals


async def tax_state(db, company_id, through, paid, *, unwound=False):
    report = await payroll_tax_balances(db, company_id=company_id, as_of=through)
    assert report["currency_code"] == "UAH"
    assert len(report["rows"]) == (0 if unwound else 3)
    assert {row["component"] for row in report["totals"]} == set(ASSESSED)
    for row in report["totals"]:
        kind = row["component"]
        amount = 0 if unwound else ASSESSED[kind]
        assert row["accrued_amount"] == amount
        assert row["paid_amount"] == paid.get(kind, 0)
        assert row["outstanding_amount"] == amount - paid.get(kind, 0)
        assert row["overpaid_amount"] == 0
    return report


@pytest.mark.parametrize("care,insured", [(False, D("400")), (True, D("800"))],
                         ids=["ordinary", "external-child-care-excluded-period"])
async def test_two_accounts_three_taxes_correction_and_reversal_preserve_payroll(employee_engine, care, insured):
    async with AsyncSession(employee_engine, expire_on_commit=False) as db:
        assert (await db.scalar(text("SELECT current_database()"))).startswith("erp_r3_copy_")
        company, actor, contract, calc, accrual, accounts, special = await setup(
            db, child_care=care, external=care, excluded_reference=care)
        company_id, actor_id, calculation_id = company.id, actor.id, calc.id
        args = dict(company_id=company_id, payroll_calculation_id=calculation_id)
        db.add(AccountingPeriod(company_id=company_id, year=2026, month=10,
            start_date=OCT1, end_date=date(2026, 10, 31), status="open", is_locked=False))
        gl = Account(company_id=company_id, code="311", name="Synthetic operating account",
            account_type=AccountType.ASSET, normal_balance=AccountNormalBalance.DEBIT,
            is_postable=True, is_system=True, is_active=True)
        db.add(gl)
        await db.flush()
        operating = BankAccount(company_id=company_id, name="Synthetic employer",
            account_number="test-employer-bank", currency_code="UAH", accounting_account_id=gl.id, is_active=True)
        db.add(operating)
        employee = await db.get(Employee, contract.employee_id)
        employee.payment_iban = "UA213223130000026007233566001"
        await db.flush()
        employer = D("3900") - insured
        await tax_state(db, company_id, SEP, {})
        start, _, _ = await ledger(db, company_id, SEP)
        assert start[accounts["378"]] == insured
        assert start[accounts["94"]] == D("800") - insured
        assert start[accounts["92"]] == D("3958")
        assert start[accounts["66"]] == D("-3003")
        assert start[accounts["64"]] == D("-897") and start[accounts["65"]] == D("-858")

        incoming = await receipt(db, company, actor, accounts, special, insured)
        funding = await register_insurance_funding(db, company_id=company_id, created_by=actor_id,
            data=funding_request(incoming, special, calc, insured, "synthetic-funding"))
        funding_id = funding.id

        async def remit(account, component, amount, key, day=SEP):
            journal = await payment(db, company, actor, accounts, account, amount, component, day)
            data = tax_request(journal, account, calc, amount, key, component)
            params = dict(company_id=company_id, created_by=actor_id, data=data)
            row = await register_tax_remittance(db, **params)
            assert (await register_tax_remittance(db, **params)).id == row.id
            return row.id

        pit = employer * D(".18")
        original_pit = await remit(operating, PIT, pit, "employer-pit")
        active_taxes = [
            await remit(special, PIT, insured * D(".18"), "insurer-pit"),
            await remit(operating, LEVY, employer * D(".05"), "employer-levy"),
            await remit(special, LEVY, insured * D(".05"), "insurer-levy"),
            await remit(operating, USC, ASSESSED[USC], "employer-usc"),
        ]
        payments = []
        for source, gross, key in ((operating, employer, "employer"), (special, insured, "insurer")):
            pay = await create_payroll_disbursement(db, **args, bank_account_id=source.id,
                payment_date=SEP, created_by=actor_id, amount=gross * D(".77"), request_key=key)
            params = dict(company_id=company_id, payroll_disbursement_id=pay.id, created_by=actor_id)
            posted = await generate_and_post_payroll_disbursement_journal(db, **params)
            assert (await generate_and_post_payroll_disbursement_journal(db, **params)).id == posted.id
            payments.append(pay.id)
        income = await read_paid_income(db, **args)
        assert income["status"] == "COMPLETE" and len(income["rows"]) == 2
        assert income["gross_paid_by_month"] == {"2026-09": "3900.00"}
        assert income["budget_remittances_used_as_withholding"] is False
        assert income["official_form_approved"] is False
        september = await tax_state(db, company_id, SEP, ASSESSED)
        september_ledger = await ledger(db, company_id, SEP)
        balances, entries, reversals = september_ledger
        assert len(entries) == 9 and not reversals and accrual.id in entries
        assert all(balances[accounts[code]] == 0 for code in ("378", "64", "65", "66"))
        assert balances[special.accounting_account_id] == 0
        assert balances[gl.id] == -(employer + ASSESSED[USC])
        originals = await frozen_records(db, company_id)
        await db.commit()

        with pytest.raises(AccountingReversalError, match="dependent payroll payouts"):
            async with db.begin_nested():
                await reverse_insurance_funding(db, company_id=company_id, funding_id=funding_id,
                    reversal_date=OCT1, reversed_by=actor_id)
        with pytest.raises(PayrollAccountingError, match="tax remittances"):
            async with db.begin_nested():
                await reverse_payroll_journal_entry(db, **args, reversal_date=OCT1, reversed_by=actor_id)
        assert await ledger(db, company_id, SEP) == september_ledger

        await reverse_tax_remittance(db, company_id=company_id, remittance_id=original_pit,
            reversal_date=OCT1, reversed_by=actor_id)
        partial = dict(ASSESSED)
        partial[PIT] -= pit
        october = await tax_state(db, company_id, OCT1, partial)
        assert (await ledger(db, company_id, OCT1))[0][accounts["64"]] == -pit
        with pytest.raises(TaxRemittanceError, match="exceeds"):
            async with db.begin_nested():
                await remit(operating, PIT, pit, "invalid-backdated", SEP)
        active_taxes.append(await remit(operating, PIT, pit, "corrected-employer-pit", OCT2))
        await tax_state(db, company_id, OCT2, ASSESSED)
        assert (await ledger(db, company_id, OCT2))[0] == balances
        assert await read_paid_income(db, **args) == income
        corrected = await frozen_records(db, company_id)
        for name, old in originals.items():
            assert corrected[name][:len(old)] == old
            assert len(corrected[name]) == len(old) + int(name in (
                PayrollTaxRemittance.__tablename__, PayrollTaxRemittanceLine.__tablename__))
        await db.commit()

    async with AsyncSession(employee_engine, expire_on_commit=False) as db:
        assert await frozen_records(db, company_id) == corrected
        for key in reversed(payments):
            await reverse_payroll_disbursement_journal(db, company_id=company_id,
                payroll_disbursement_id=key, reversal_date=OCT3, reversed_by=actor_id)
        assert (await ledger(db, company_id, OCT3))[0][accounts["66"]] == D("-3003")
        await tax_state(db, company_id, OCT3, ASSESSED)
        with pytest.raises(PayrollDisbursementSourceStateError, match="remaining"):
            async with db.begin_nested():
                await create_payroll_disbursement(db, **args, bank_account_id=operating.id, payment_date=SEP,
                    amount=D(".01"), created_by=actor_id, request_key="invalid-backdated-income")
        for key in active_taxes:
            await reverse_tax_remittance(db, company_id=company_id, remittance_id=key,
                reversal_date=OCT4, reversed_by=actor_id)
        await tax_state(db, company_id, OCT4, {})
        with pytest.raises(PayrollAccountingError, match="insurance funding"):
            async with db.begin_nested():
                await reverse_payroll_journal_entry(db, **args, reversal_date=OCT4, reversed_by=actor_id)
        await reverse_insurance_funding(db, company_id=company_id, funding_id=funding_id,
            reversal_date=OCT4, reversed_by=actor_id)
        assert (await ledger(db, company_id, OCT4))[0] == start
        reversal = await reverse_payroll_journal_entry(db, **args, reversal_date=OCT5, reversed_by=actor_id)
        assert reversal.reversal_of_id == accrual.id
        await db.commit()

    async with AsyncSession(employee_engine) as db:
        await tax_state(db, company_id, OCT5, {}, unwound=True)
        assert await tax_state(db, company_id, SEP, ASSESSED) == september
        assert await tax_state(db, company_id, OCT1, partial) == october
        assert await ledger(db, company_id, SEP) == september_ledger
        final, entries, reversals = await ledger(db, company_id, OCT5)
        assert len(entries) == 20 and len(reversals) == 10
        assert set(entries) == set(reversals) | set(reversals.values())
        assert all(balance == 0 for balance in final.values())
        assert await frozen_records(db, company_id) == corrected
        reversed_dates = (await db.scalars(select(PayrollDisbursement.reversed_on)
            .where(PayrollDisbursement.company_id == company_id))).all()
        assert reversed_dates == [OCT3, OCT3]

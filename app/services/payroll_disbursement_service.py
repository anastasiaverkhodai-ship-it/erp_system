from __future__ import annotations

from datetime import date, datetime, timezone
from decimal import Decimal

from app.services.payroll_mutation_guard import serialized_payroll_mutation

from sqlalchemy import select, func, or_, and_
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.models.account import Account
from app.models.bank_account import BankAccount
from app.models.employee import Employee
from app.models.employment_contract import EmploymentContract
from app.models.journal_entry import JournalEntry, JournalEntryStatus
from app.models.journal_entry_line import JournalEntryLine
from app.models.payroll import PayrollCalculation, PayrollPeriod
from app.models.payroll_disbursement import PayrollDisbursement
from app.models.payroll_advance import PayrollAdvance
from app.models.payroll_statutory import PayrollStatutoryResult
from app.models.payroll_deduction_result import PayrollDeductionResult
from app.services.payroll_deduction_result_service import (
    calculate_payroll_deduction_result,
    require_authorized_deduction_result,
)
from app.services.accounting_account_role_resolver import (
    AccountingAccountRoleResolutionError,
    resolve_company_account_roles,
)
from app.services.accounting_account_roles import AccountingAccountRole
from app.services.accounting_posting import post_journal_entry
from app.services.accounting_reversal import reverse_journal_entry


class PayrollDisbursementError(Exception):
    pass


class PayrollDisbursementNotFoundError(PayrollDisbursementError):
    pass


class PayrollDisbursementSourceStateError(PayrollDisbursementError):
    pass


class PayrollDisbursementCurrencyError(PayrollDisbursementError):
    pass


async def get_payroll_disbursement(
    db: AsyncSession,
    *,
    company_id: int,
    payroll_calculation_id: int,
    request_key: str | None = None,
) -> PayrollDisbursement | None:
    return (
        await db.execute(
            select(PayrollDisbursement).execution_options(populate_existing=True).where(
                PayrollDisbursement.request_key == (request_key or f"payroll:{payroll_calculation_id}"),
                PayrollDisbursement.company_id == company_id,
                PayrollDisbursement.payroll_calculation_id
                == payroll_calculation_id,
            )
        )
    ).scalar_one_or_none()


@serialized_payroll_mutation(PayrollDisbursementSourceStateError)
async def create_payroll_disbursement(
    db: AsyncSession,
    *,
    company_id: int,
    payroll_calculation_id: int,
    bank_account_id: int | None,
    payment_date: date,
    created_by: int,
    amount: Decimal | None = None,
    request_key: str | None = None,
    cash_desk_id: int | None = None,
) -> PayrollDisbursement:
    if (bank_account_id is None) == (cash_desk_id is None):
        raise PayrollDisbursementSourceStateError(
            "Exactly one bank or cash source is required"
        )
    if bank_account_id is not None and bank_account_id <= 0:
        raise PayrollDisbursementSourceStateError(
            "Invalid bank account ID"
        )
    if cash_desk_id is not None and cash_desk_id <= 0:
        raise PayrollDisbursementSourceStateError(
            "Invalid cash desk ID"
        )
    if amount is not None and request_key is None:
        raise PayrollDisbursementSourceStateError('Partial disbursement requires request_key')
    key = request_key.strip() if request_key is not None else f"payroll:{payroll_calculation_id}"
    if not key or len(key) > 200:
        raise PayrollDisbursementSourceStateError('Invalid disbursement request key')
    from app.services.payroll_severance_financial_guard import (
        require_severance_financial_classification,
    )
    await require_severance_financial_classification(
        db,
        company_id=company_id,
        payroll_calculation_id=payroll_calculation_id,
        error_type=PayrollDisbursementSourceStateError,
        consumer="payment",
    )

    existing = await get_payroll_disbursement(
        db,
        company_id=company_id,
        payroll_calculation_id=payroll_calculation_id,
        request_key=key,
    )
    if existing is not None:
        if existing.cancelled_at is not None:
            raise PayrollDisbursementSourceStateError('Disbursement cancelled; use a new request key')
        requested_amount = existing.amount if amount is None else amount
        if (existing.bank_account_id != bank_account_id or existing.cash_desk_id != cash_desk_id or existing.payment_date != payment_date
            or (requested_amount is None or Decimal(existing.amount) != Decimal(requested_amount))):
            raise PayrollDisbursementSourceStateError(
                'Existing disbursement has different bank account or payment date')
        return existing

    calculation = (
        await db.execute(
            select(PayrollCalculation).where(
                PayrollCalculation.company_id == company_id,
                PayrollCalculation.id == payroll_calculation_id,
            )
        )
    ).scalar_one_or_none()
    if calculation is None:
        raise PayrollDisbursementNotFoundError(
            "Payroll calculation not found"
        )

    from app.services.payroll_revision_service import require_current_calculation
    await require_current_calculation(db, calculation=calculation, error_type=PayrollDisbursementSourceStateError)

    statutory = (
        await db.execute(
            select(PayrollStatutoryResult).where(
                PayrollStatutoryResult.company_id == company_id,
                PayrollStatutoryResult.payroll_calculation_id
                == calculation.id,
            )
        )
    ).scalar_one_or_none()
    if statutory is None:
        raise PayrollDisbursementSourceStateError(
            "Payroll statutory result is required before disbursement"
        )

    contract = (
        await db.execute(
            select(EmploymentContract).where(
                EmploymentContract.company_id == company_id,
                EmploymentContract.id
                == calculation.employment_contract_id,
            )
        )
    ).scalar_one_or_none()
    if contract is None:
        raise PayrollDisbursementSourceStateError(
            "Employment contract not found"
        )

    employee = (
        await db.execute(
            select(Employee).where(
                Employee.company_id == company_id,
                Employee.id == contract.employee_id,
            )
        )
    ).scalar_one_or_none()
    if employee is None:
        raise PayrollDisbursementSourceStateError(
            "Employee not found"
        )

    from app.services.payroll_psp_recovery_guards import require_recovery_settlement
    await require_recovery_settlement(db, company_id=company_id, employee_id=employee.id,
        payment_date=payment_date, error_type=PayrollDisbursementSourceStateError)
    iban = None
    bank_account = None
    cash_desk = None

    if bank_account_id is not None:
        iban = getattr(employee, "payment_iban", None)
        if not iban:
            raise PayrollDisbursementSourceStateError(
                "Employee payment IBAN is required"
            )
        bank_account = await db.scalar(
            select(BankAccount).where(
                BankAccount.company_id == company_id,
                BankAccount.id == bank_account_id,
            )
        )
        if bank_account is None:
            raise PayrollDisbursementNotFoundError(
                "Bank account not found"
            )
        if not bank_account.is_active:
            raise PayrollDisbursementSourceStateError(
                "Bank account must be active"
            )
        if (
            bank_account.currency_code != calculation.currency_code
            or statutory.currency_code != calculation.currency_code
        ):
            raise PayrollDisbursementCurrencyError(
                "Payroll and bank account currencies must match"
            )
    else:
        from app.models.cash_desk import CashDesk

        cash_desk = await db.scalar(
            select(CashDesk).where(
                CashDesk.company_id == company_id,
                CashDesk.id == cash_desk_id,
            )
        )
        if cash_desk is None:
            raise PayrollDisbursementNotFoundError(
                "Cash desk not found in company"
            )
        if not cash_desk.is_active:
            raise PayrollDisbursementSourceStateError(
                "Cash desk must be active"
            )
        if (
            cash_desk.currency_code != calculation.currency_code
            or statutory.currency_code != calculation.currency_code
        ):
            raise PayrollDisbursementCurrencyError(
                "Payroll and cash desk currencies must match"
            )
        cash_gl = await db.scalar(
            select(Account).where(
                Account.company_id == company_id,
                Account.id == cash_desk.accounting_account_id,
            )
        )
        if (
            cash_gl is None
            or not cash_gl.is_active
            or not cash_gl.is_postable
        ):
            raise PayrollDisbursementSourceStateError(
                "Cash desk accounting account must be active and postable"
            )

    deduction_result = await db.scalar(
        select(PayrollDeductionResult).where(
            PayrollDeductionResult.company_id == company_id,
            PayrollDeductionResult.payroll_calculation_id
            == calculation.id,
        )
    )

    from app.services.payroll_deduction_execution_service import preparing
    if deduction_result is None and not preparing(db):
        deduction_result = await calculate_payroll_deduction_result(
            db,
            company_id=company_id,
            payroll_calculation_id=calculation.id,
            calculated_by=created_by,
        )

    require_authorized_deduction_result(deduction_result)

    if deduction_result is not None:
        if (
            deduction_result.payroll_statutory_result_id
            != statutory.id
        ):
            raise PayrollDisbursementSourceStateError(
                "Payroll deduction result statutory provenance mismatch"
            )

        if (
            deduction_result.employment_contract_id
            != calculation.employment_contract_id
        ):
            raise PayrollDisbursementSourceStateError(
                "Payroll deduction result contract mismatch"
            )

        if (
            str(deduction_result.currency_code).upper()
            != str(calculation.currency_code).upper()
        ):
            raise PayrollDisbursementCurrencyError(
                "Payroll deduction result currency mismatch"
            )

        if (
            Decimal(deduction_result.statutory_net_amount)
            != Decimal(statutory.net_amount)
        ):
            raise PayrollDisbursementSourceStateError(
                "Payroll deduction result statutory net mismatch"
            )

        payable_ceiling = Decimal(
            deduction_result.final_payable_amount
        )
    else:
        payable_ceiling = Decimal(statutory.net_amount)

    if deduction_result is not None:
        deduction_journal = await db.scalar(select(JournalEntry).where(
            JournalEntry.company_id == company_id,
            JournalEntry.payroll_deduction_result_id == deduction_result.id,
            JournalEntry.reversal_of_id.is_(None)))
        if deduction_journal is not None and deduction_journal.status == JournalEntryStatus.REVERSED:
            reversed_date = await db.scalar(select(JournalEntry.entry_date).where(
                JournalEntry.company_id == company_id, JournalEntry.reversal_of_id == deduction_journal.id,
                JournalEntry.status == JournalEntryStatus.POSTED))
            if reversed_date is None or payment_date < reversed_date:
                raise PayrollDisbursementSourceStateError('Disbursement cannot precede deduction reversal')
            payable_ceiling = Decimal(statutory.net_amount)

    from app.services.payroll_sick_mixed_release import require_releasable_sick_payment
    await require_releasable_sick_payment(db, company_id, calculation.id, PayrollDisbursementSourceStateError)
    from app.services.payroll_sick_financial_sources import sick_settlement_chain
    settlement_calculation_ids = await sick_settlement_chain(db,
        company_id=company_id, calculation_id=calculation.id)

    reserved = await db.scalar(select(func.coalesce(func.sum(PayrollDisbursement.amount + PayrollDisbursement.withheld_amount), 0))
        .outerjoin(JournalEntry, and_(
            JournalEntry.company_id == PayrollDisbursement.company_id,
            JournalEntry.payroll_disbursement_id == PayrollDisbursement.id,
            JournalEntry.reversal_of_id.is_(None)))
        .where(PayrollDisbursement.company_id == company_id,
            PayrollDisbursement.payroll_calculation_id.in_(settlement_calculation_ids),
            PayrollDisbursement.cancelled_at.is_(None),
            or_(JournalEntry.id.is_(None), JournalEntry.status != JournalEntryStatus.REVERSED)))
    advance_reserved = await db.scalar(
        select(
            func.coalesce(
                func.sum(PayrollAdvance.paid_amount + PayrollAdvance.withheld_amount),
                0,
            )
        )
        .outerjoin(
            JournalEntry,
            and_(
                JournalEntry.company_id
                == PayrollAdvance.company_id,
                JournalEntry.payroll_advance_id
                == PayrollAdvance.id,
                JournalEntry.reversal_of_id.is_(None),
            ),
        )
        .where(
            PayrollAdvance.company_id == company_id,
            PayrollAdvance.payroll_period_id
            == calculation.payroll_period_id,
            PayrollAdvance.employment_contract_id
            == calculation.employment_contract_id,
            or_(
                JournalEntry.id.is_(None),
                JournalEntry.status
                != JournalEntryStatus.REVERSED,
            ),
        )
    )

    # A later reversal cannot finance a backdated disbursement.
    from sqlalchemy.orm import aliased
    original_advance = aliased(JournalEntry)
    late_reversed = await db.scalar(select(func.coalesce(func.sum(PayrollAdvance.paid_amount + PayrollAdvance.withheld_amount), 0))
        .join(original_advance, and_(original_advance.company_id == company_id,
            original_advance.payroll_advance_id == PayrollAdvance.id, original_advance.reversal_of_id.is_(None)))
        .join(JournalEntry, and_(JournalEntry.company_id == company_id,
            JournalEntry.reversal_of_id == original_advance.id, JournalEntry.status == JournalEntryStatus.POSTED))
        .where(PayrollAdvance.company_id == company_id,
            PayrollAdvance.payroll_period_id == calculation.payroll_period_id,
            PayrollAdvance.employment_contract_id == calculation.employment_contract_id,
            original_advance.status == JournalEntryStatus.REVERSED, JournalEntry.entry_date > payment_date))
    advance_reserved = Decimal(advance_reserved or 0) + Decimal(late_reversed or 0)

    original_payment = aliased(JournalEntry)
    late_reversed_payments = await db.scalar(
        select(func.coalesce(func.sum(PayrollDisbursement.amount + PayrollDisbursement.withheld_amount), 0))
        .join(original_payment, and_(original_payment.company_id == company_id,
            original_payment.payroll_disbursement_id == PayrollDisbursement.id,
            original_payment.reversal_of_id.is_(None)))
        .join(JournalEntry, and_(JournalEntry.company_id == company_id,
            JournalEntry.reversal_of_id == original_payment.id,
            JournalEntry.status == JournalEntryStatus.POSTED))
        .where(PayrollDisbursement.company_id == company_id,
            PayrollDisbursement.payroll_calculation_id.in_(settlement_calculation_ids),
            original_payment.status == JournalEntryStatus.REVERSED,
            JournalEntry.entry_date > payment_date))
    reserved = Decimal(reserved or 0) + Decimal(late_reversed_payments or 0)
    from app.services.payroll_sick_settlement_service import available_return_credit
    reserved -= await available_return_credit(db, company_id=company_id,
        calculation_ids=settlement_calculation_ids, kind='employee', from_date=payment_date)


    from app.services.payroll_severance_payment_service import severance_net
    try:
        protected_net = await severance_net(db, company_id=company_id, payroll_calculation_id=calculation.id)
    except ValueError as exc:
        raise PayrollDisbursementSourceStateError(str(exc)) from exc
    if protected_net and advance_reserved > Decimal(statutory.net_amount) - protected_net:
        raise PayrollDisbursementSourceStateError('Advance offset cannot consume protected severance')

    from app.services.payroll_psp_recovery_collection import payroll_recovery_available_adjustment
    payable_ceiling += await payroll_recovery_available_adjustment(db, company_id=company_id,
        calculation_id=calculation.id, payment_date=payment_date)
    amount = payable_ceiling - Decimal(reserved) - advance_reserved if amount is None else Decimal(amount)
    if not amount.is_finite() or amount != amount.quantize(Decimal('0.01')):
        raise PayrollDisbursementSourceStateError('Disbursement amount must be finite money')
    if amount <= 0:
        raise PayrollDisbursementSourceStateError('No positive remaining payroll amount to disburse')

    if (
        Decimal(reserved)
        + advance_reserved
        + amount
        > payable_ceiling
    ):

        raise PayrollDisbursementSourceStateError(
            "Disbursement exceeds remaining employee payable "
            "after payroll deductions and payroll advance offset"
        )
    key_owner = await db.scalar(select(PayrollDisbursement.id).where(
        PayrollDisbursement.company_id == company_id, PayrollDisbursement.request_key == key))
    if key_owner is not None:
        raise PayrollDisbursementSourceStateError('Request key belongs to another payroll calculation')

    row = PayrollDisbursement(
        company_id=company_id,
        request_key=key,
        payroll_calculation_id=calculation.id,
        employee_id=employee.id,
        bank_account_id=(
            bank_account.id if bank_account is not None else None
        ),
        cash_desk_id=(
            cash_desk.id if cash_desk is not None else None
        ),
        cash_account_id_snapshot=(
            cash_gl.id if cash_desk is not None else None
        ),
        employee_iban_snapshot=iban,
        amount=amount,
        currency_code=calculation.currency_code,
        payment_date=payment_date,
        created_by=created_by,
    )
    db.add(row)
    await db.flush()
    return row


async def get_payroll_disbursement_journal(
    db: AsyncSession,
    *,
    company_id: int,
    payroll_disbursement_id: int,
) -> JournalEntry | None:
    return (
        await db.execute(
            select(JournalEntry).execution_options(populate_existing=True)
            .options(selectinload(JournalEntry.lines))
            .where(
                JournalEntry.company_id == company_id,
                JournalEntry.payroll_disbursement_id
                == payroll_disbursement_id,
                JournalEntry.reversal_of_id.is_(None),
            )
        )
    ).scalar_one_or_none()


@serialized_payroll_mutation(PayrollDisbursementSourceStateError)
async def generate_and_post_payroll_disbursement_journal(
    db: AsyncSession,
    *,
    company_id: int,
    payroll_disbursement_id: int,
    created_by: int,
) -> JournalEntry:
    from app.services.payroll_severance_financial_guard import (
        require_severance_financial_classification,
    )

    source_disbursement = (
        await db.execute(
            select(PayrollDisbursement)
            .where(
                PayrollDisbursement.company_id == company_id,
                PayrollDisbursement.id == payroll_disbursement_id,
            )
        )
    ).scalar_one_or_none()

    if source_disbursement is None:
        raise PayrollDisbursementNotFoundError(
            "Payroll disbursement not found"
        )

    if source_disbursement.payroll_calculation_id is not None:
        await require_severance_financial_classification(
            db,
            company_id=company_id,
            payroll_calculation_id=source_disbursement.payroll_calculation_id,
            error_type=PayrollDisbursementSourceStateError,
            consumer="payment",
        )

    existing = await get_payroll_disbursement_journal(
        db,
        company_id=company_id,
        payroll_disbursement_id=payroll_disbursement_id,
    )
    if existing is not None:
        if existing.status != JournalEntryStatus.POSTED:
            raise PayrollDisbursementSourceStateError('Disbursement is not active; use a new request key after reversal')
        return existing

    disbursement = (
        await db.execute(
            select(PayrollDisbursement).execution_options(populate_existing=True).where(
                PayrollDisbursement.company_id == company_id,
                PayrollDisbursement.id == payroll_disbursement_id,
            )
        )
    ).scalar_one_or_none()
    if disbursement is None:
        raise PayrollDisbursementNotFoundError(
            "Payroll disbursement not found"
        )

    from app.services.payroll_sick_mixed_release import require_releasable_sick_payment
    await require_releasable_sick_payment(db, company_id, disbursement.payroll_calculation_id,
                                          PayrollDisbursementSourceStateError)
    if (disbursement.bank_account_id is None) == (
        disbursement.cash_desk_id is None
    ):
        raise PayrollDisbursementSourceStateError(
            "Invalid payroll payment source"
        )

    money_gl = None

    if disbursement.bank_account_id is not None:
        bank_account = await db.scalar(
            select(BankAccount).where(
                BankAccount.company_id == company_id,
                BankAccount.id == disbursement.bank_account_id,
            )
        )
        if bank_account is None or not bank_account.is_active:
            raise PayrollDisbursementSourceStateError(
                "Active bank account is required"
            )
        if bank_account.currency_code != disbursement.currency_code:
            raise PayrollDisbursementCurrencyError(
                "Bank account currency does not match disbursement"
            )
        if not disbursement.employee_iban_snapshot:
            raise PayrollDisbursementSourceStateError(
                "Bank disbursement requires employee IBAN"
            )
        money_gl = await db.scalar(
            select(Account).where(
                Account.company_id == company_id,
                Account.id == bank_account.accounting_account_id,
            )
        )
        if money_gl is None:
            raise PayrollDisbursementSourceStateError(
                "Bank accounting account not found"
            )
        if not money_gl.is_active or not money_gl.is_postable:
            raise PayrollDisbursementSourceStateError(
                "Bank accounting account must be active and postable"
            )
    else:
        from app.models.cash_desk import CashDesk

        cash_desk = await db.scalar(
            select(CashDesk).where(
                CashDesk.company_id == company_id,
                CashDesk.id == disbursement.cash_desk_id,
            )
        )
        if cash_desk is None or not cash_desk.is_active:
            raise PayrollDisbursementSourceStateError(
                "Active company cash desk is required"
            )
        if cash_desk.currency_code != disbursement.currency_code:
            raise PayrollDisbursementCurrencyError(
                "Cash desk currency does not match disbursement"
            )
        if disbursement.employee_iban_snapshot is not None:
            raise PayrollDisbursementSourceStateError(
                "Cash disbursement cannot contain employee IBAN"
            )
        money_gl = await db.scalar(
            select(Account).where(
                Account.company_id == company_id,
                Account.id == disbursement.cash_account_id_snapshot,
            )
        )
        if (
            disbursement.cash_account_id_snapshot is None
            or money_gl is None
            or not money_gl.is_active
            or not money_gl.is_postable
        ):
            raise PayrollDisbursementSourceStateError(
                "Cash accounting account must be active and postable"
            )

    try:
        accounts = await resolve_company_account_roles(
            db,
            company_id=company_id,
            roles=(AccountingAccountRole.PAYROLL_NET_PAYABLE,),
        )
    except AccountingAccountRoleResolutionError as exc:
        raise PayrollDisbursementError(str(exc)) from exc

    payable = accounts[
        AccountingAccountRole.PAYROLL_NET_PAYABLE
    ]
    amount = Decimal(disbursement.amount)

    if money_gl.id == payable.id:
        raise PayrollDisbursementSourceStateError(
            "Payroll payable and money accounts must be distinct"
        )

    if disbursement.cash_desk_id is not None:
        from app.services.cash_physical_posting_enforcement import (
            lock_cash_posting_scope,
        )
        await lock_cash_posting_scope(
            db,
            company_id=company_id,
            cash_desk_id=disbursement.cash_desk_id,
        )
    journal = JournalEntry(
        company_id=company_id,
        payroll_disbursement_id=disbursement.id,
        entry_date=disbursement.payment_date,
        description=(
            "Payroll disbursement "
            f"{disbursement.id}"
        ),
        status=JournalEntryStatus.DRAFT,
        created_by=created_by,
    )
    journal.lines = [
        JournalEntryLine(
            line_no=1,
            account_id=payable.id,
            debit=amount + disbursement.withheld_amount,
            credit=Decimal("0.00"),
            description="Payroll net payable settlement",
        ),
        JournalEntryLine(
            line_no=2,
            account_id=money_gl.id,
            debit=Decimal("0.00"),
            credit=amount,
            description=(
                "Payroll bank disbursement"
                if disbursement.bank_account_id is not None
                else "Payroll cash disbursement"
            ),
        ),
    ]

    from app.services.payroll_deduction_execution_service import journal_withholding_lines
    journal.lines.extend(await journal_withholding_lines(db, company_id, disbursement_id=disbursement.id))

    db.add(journal)
    await db.flush()

    from app.services.cash_direct_gl_guard import (
        cash_gl_lifecycle_scope,
    )
    with cash_gl_lifecycle_scope(
        db, "payroll", disbursement.id, "post"
    ):
        posted_journal = await post_journal_entry(
            db, company_id, journal.id
        )

    if disbursement.cash_desk_id is not None:
        from app.services.payroll_cash_document_service import (
            ensure_payroll_cash_issue_document,
        )

        await ensure_payroll_cash_issue_document(
            db,
            company_id=company_id,
            payroll_disbursement_id=disbursement.id,
            created_by=created_by,
        )

    if disbursement.cash_desk_id is not None:
        from app.services.cash_physical_posting_enforcement import (
            enforce_cash_posting_chronology,
        )
        await enforce_cash_posting_chronology(
            db,
            company_id=company_id,
            cash_desk_id=disbursement.cash_desk_id,
            as_of_date=disbursement.payment_date,
        )
    from app.services.payroll_paid_income_service import freeze_paid_income
    from app.services.payroll_paid_income_calculation import PaidIncomeError
    from app.services.payroll_advance_tax_source_proof import AdvanceTaxSourceProofError
    try:
        await freeze_paid_income(db, company_id=company_id, payment=disbursement, journal=posted_journal)
    except (PaidIncomeError, AdvanceTaxSourceProofError) as exc:
        raise PayrollDisbursementSourceStateError(str(exc)) from exc
    return posted_journal


@serialized_payroll_mutation(PayrollDisbursementSourceStateError)
async def reverse_payroll_disbursement_journal(
    db: AsyncSession,
    *,
    company_id: int,
    payroll_disbursement_id: int,
    reversal_date: date,
    reversed_by: int,
) -> JournalEntry:
    original = await get_payroll_disbursement_journal(
        db,
        company_id=company_id,
        payroll_disbursement_id=payroll_disbursement_id,
    )
    if original is None:
        raise PayrollDisbursementNotFoundError(
            "Payroll disbursement journal not found"
        )

    cash_reversal_source = await db.scalar(
        select(PayrollDisbursement).where(
            PayrollDisbursement.company_id == company_id,
            PayrollDisbursement.id == payroll_disbursement_id,
        )
    )
    if (
        cash_reversal_source is not None
        and cash_reversal_source.cash_desk_id is not None
    ):
        from app.services.cash_physical_posting_enforcement import (
            lock_cash_posting_scope,
        )
        await lock_cash_posting_scope(
            db,
            company_id=company_id,
            cash_desk_id=cash_reversal_source.cash_desk_id,
        )
    from app.services.cash_direct_gl_guard import (
        cash_gl_lifecycle_scope,
    )
    with cash_gl_lifecycle_scope(
        db, "payroll", payroll_disbursement_id, "reverse"
    ):
        reversal_journal = await reverse_journal_entry(
            db,
            company_id,
            original.id,
            reversal_date,
            reversed_by,
        )

    if original.payroll_disbursement_id is not None:
        from app.services.payroll_cash_document_service import (
            ensure_payroll_cash_reversal_document,
        )

        cash_payout = await db.scalar(
            select(PayrollDisbursement).where(
                PayrollDisbursement.company_id == company_id,
                PayrollDisbursement.id == payroll_disbursement_id,
            )
        )

        if (
            cash_payout is not None
            and cash_payout.cash_desk_id is not None
        ):
            await ensure_payroll_cash_reversal_document(
                db,
                company_id=company_id,
                payroll_disbursement_id=payroll_disbursement_id,
                created_by=reversed_by,
            )

    if (
        cash_reversal_source is not None
        and cash_reversal_source.cash_desk_id is not None
    ):
        from app.services.cash_physical_posting_enforcement import (
            enforce_cash_posting_chronology,
        )
        await enforce_cash_posting_chronology(
            db,
            company_id=company_id,
            cash_desk_id=cash_reversal_source.cash_desk_id,
            as_of_date=reversal_date,
        )
    return reversal_journal


async def list_payroll_disbursements(db, *, company_id, payroll_calculation_id):
    return list((await db.scalars(select(PayrollDisbursement).execution_options(populate_existing=True).where(
        PayrollDisbursement.company_id == company_id,
        PayrollDisbursement.payroll_calculation_id == payroll_calculation_id,
    ).order_by(PayrollDisbursement.id))).all())


@serialized_payroll_mutation(PayrollDisbursementSourceStateError)
async def cancel_payroll_disbursement(db, *, company_id, payroll_disbursement_id, cancelled_by):
    row = await db.scalar(select(PayrollDisbursement).where(
        PayrollDisbursement.company_id == company_id,
        PayrollDisbursement.id == payroll_disbursement_id,
    ).execution_options(populate_existing=True))
    if row is None:
        raise PayrollDisbursementNotFoundError('Payroll disbursement not found')
    if row.cancelled_at is not None:
        return row
    journal = await get_payroll_disbursement_journal(db, company_id=company_id,
        payroll_disbursement_id=payroll_disbursement_id)
    if journal is not None and journal.status != JournalEntryStatus.REVERSED:
        raise PayrollDisbursementSourceStateError('Reverse or remove the disbursement journal before cancelling')
    from app.services.payroll_severance_payment_service import require_severance_payment_reversible
    await require_severance_payment_reversible(db, company_id=company_id,
        payment_id=row.id, error_type=PayrollDisbursementSourceStateError)
    row.cancelled_at = datetime.now(timezone.utc)
    row.cancelled_by = cancelled_by
    await db.flush()
    return row

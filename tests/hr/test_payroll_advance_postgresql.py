from __future__ import annotations

from datetime import UTC, date, datetime
from decimal import Decimal
from uuid import uuid4

import pytest
from payroll_migrated_evidence_fixtures import migrated_evidence_engine
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import (
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)

import app.models
from app.models.account import Account
from app.models.accounting_period import AccountingPeriod
from app.models.bank_account import BankAccount
from app.models.company import Company
from app.models.employee import Employee
from app.models.employee_salary_rate import EmployeeSalaryRate
from app.models.employment_contract import EmploymentContract
from app.models.journal_entry import JournalEntry
from app.models.journal_entry_line import JournalEntryLine
from app.models.payment import Payment
from app.models.payroll import (
    PayrollInput,
    PayrollInputSalarySlice,
    PayrollPeriod,
    PayrollPeriodStatus,
)
from app.models.payroll_advance import PayrollAdvance
from app.models.payroll_statutory import PayrollStatutoryComponent
from app.models.user import User
from app.services.account_types import (
    AccountNormalBalance,
    AccountType,
)
from app.services.payroll_advance_service import (
    PayrollAdvanceNotFoundError,
    PayrollAdvanceSourceStateError,
    create_payroll_advance,
    generate_and_post_payroll_advance_journal,
    get_payroll_advance,
    get_payroll_advance_journal,
    reverse_payroll_advance_journal,
)
from app.services.payroll_calculation_service import calculate_payroll_input
from app.services.payroll_disbursement_service import (
    PayrollDisbursementSourceStateError,
    create_payroll_disbursement,
)
from app.services.payroll_statutory_service import (
    calculate_payroll_statutory_result,
    create_statutory_rate,
)

def _postgres_url():
    from app.core.config import settings

    url = settings.database_url

    if not url or "postgresql" not in url:
        raise RuntimeError("Real PostgreSQL database_url is required")

    if url.startswith("postgresql://"):
        url = (
            "postgresql+asyncpg://"
            + url[len("postgresql://"):]
        )
    elif url.startswith("postgresql+psycopg://"):
        url = (
            "postgresql+asyncpg://"
            + url[len("postgresql+psycopg://"):]
        )

    return url


def _required_values(model, overrides):
    values = dict(overrides)

    for col in model.__table__.columns:
        if col.name in values:
            continue
        if col.primary_key and col.autoincrement:
            continue
        if col.nullable:
            continue
        if col.default is not None or col.server_default is not None:
            continue

        name = col.name.lower()

        if name.endswith("_id"):
            continue

        try:
            python_type = col.type.python_type
        except Exception:
            python_type = None

        if python_type is str:
            values[col.name] = f"e2e-{col.name}"
        elif python_type is int:
            values[col.name] = 1
        elif python_type is bool:
            values[col.name] = True
        elif python_type is date:
            values[col.name] = date(2026, 1, 1)
        elif python_type is Decimal:
            values[col.name] = Decimal("1.00")

    return values


async def _seed_identity(session):
    token = uuid4().hex[:10]

    company = Company(
        **_required_values(
            Company,
            {
                "name": f"Payroll Disbursement E2E {token}",
            },
        )
    )
    session.add(company)
    await session.flush()

    user_values = _required_values(
        User,
        {
            "email": f"payroll-disbursement-{token}@example.com",
            "password_hash": "not-a-real-password",
            "first_name": "Payroll",
            "last_name": "Disbursement",
        },
    )

    if "username" in User.__table__.c:
        user_values.setdefault(
            "username",
            f"payroll-disbursement-{token}",
        )

    if "hashed_password" in User.__table__.c:
        user_values.setdefault(
            "hashed_password",
            "not-a-real-password",
        )

    if "is_active" in User.__table__.c:
        user_values["is_active"] = True

    user = User(**user_values)
    session.add(user)
    await session.flush()

    employee = Employee(
        **_required_values(
            Employee,
            {
                "company_id": company.id,
                "employee_number": f"PD-{token}",
                "first_name": "Payroll",
                "last_name": "Disbursement",
                "payment_iban": "UA123456789012345678901234567",
                "hire_date": date(2026, 1, 1),
                "created_by": user.id,
                "status": "active",
            },
        )
    )
    session.add(employee)
    await session.flush()

    contract = EmploymentContract(
        **_required_values(
            EmploymentContract,
            {
                "company_id": company.id,
                "employee_id": employee.id,
                "contract_number": f"PD-C-{token}",
                "contract_type": "standard",
                "work_arrangement": "full_time",
                "start_date": date(2026, 1, 1),
                "end_date": None,
                "status": "active",
                "created_by": user.id,
            },
        )
    )
    session.add(contract)
    await session.flush()

    return company, user, employee, contract



@pytest.mark.asyncio
@pytest.mark.parametrize("migrated_evidence_engine", ["advance_financial"], indirect=True)
async def test_payroll_advance_real_postgresql_e2e(migrated_evidence_engine):
    engine = migrated_evidence_engine

    Session = async_sessionmaker(
        engine,
        class_=AsyncSession,
        expire_on_commit=False,
    )

    try:
        async with Session() as db:
            async with db.begin():
                company, user, employee, contract = await _seed_identity(db)

                period = PayrollPeriod(
                    company_id=company.id,
                    year=2026,
                    month=9,
                    start_date=date(2026, 9, 1),
                    end_date=date(2026, 9, 30),
                    status=PayrollPeriodStatus.DRAFT,
                    created_by=user.id,
                )
                db.add(period)

                db.add(
                    AccountingPeriod(
                        company_id=company.id,
                        year=2026,
                        month=9,
                        start_date=date(2026, 9, 1),
                        end_date=date(2026, 9, 30),
                        status="open",
                        is_locked=False,
                    )
                )

                payroll_payable = Account(
                    company_id=company.id,
                    code="66",
                    name="Payroll payable",
                    account_type=AccountType.LIABILITY,
                    normal_balance=AccountNormalBalance.CREDIT,
                    is_postable=True,
                    is_system=True,
                    is_active=True,
                )
                bank_gl = Account(
                    company_id=company.id,
                    code="311",
                    name="Current bank account",
                    account_type=AccountType.ASSET,
                    normal_balance=AccountNormalBalance.DEBIT,
                    is_postable=True,
                    is_system=False,
                    is_active=True,
                )
                db.add_all([payroll_payable, bank_gl])
                await db.flush()

                bank = BankAccount(
                    company_id=company.id,
                    name="Payroll Advance UAH Bank",
                    account_number=f"UA-ADVANCE-{uuid4().hex[:10]}",
                    currency_code="UAH",
                    accounting_account_id=bank_gl.id,
                    is_active=True,
                )
                db.add(bank)
                await db.flush()

                payment_date = date(2026, 9, 15)

                with pytest.raises(
                    PayrollAdvanceSourceStateError,
                    match="below minimum",
                ):
                    async with db.begin_nested():
                        await create_payroll_advance(
                            db,
                            company_id=company.id,
                            payroll_period_id=period.id,
                            employment_contract_id=contract.id,
                            bank_account_id=bank.id,
                            advance_percentage=Decimal("40"),
                            calculation_base_amount=Decimal("10000.00"),
                            minimum_due_amount=Decimal("4000.01"),
                            currency_code="UAH",
                            payment_date=payment_date,
                            created_by=user.id,
                        )

                advance = await create_payroll_advance(
                    db,
                    company_id=company.id,
                    payroll_period_id=period.id,
                    employment_contract_id=contract.id,
                    bank_account_id=bank.id,
                    advance_percentage=Decimal("40"),
                    calculation_base_amount=Decimal("10000.00"),
                    minimum_due_amount=Decimal("1000.00"),
                    currency_code="UAH",
                    payment_date=payment_date,
                    created_by=user.id,
                )
                await db.flush()

                assert Decimal(advance.advance_percentage) == Decimal("40")
                assert Decimal(advance.calculation_base_amount) == Decimal(
                    "10000.00"
                )
                assert Decimal(advance.calculated_amount) == Decimal("4000.00")
                assert Decimal(advance.minimum_due_amount) == Decimal("1000.00")
                assert Decimal(advance.paid_amount) == Decimal("4000.00")
                assert advance.currency_code == "UAH"
                assert advance.payment_date == payment_date

                original_advance_id = advance.id

                repeated = await create_payroll_advance(
                    db,
                    company_id=company.id,
                    payroll_period_id=period.id,
                    employment_contract_id=contract.id,
                    bank_account_id=bank.id,
                    advance_percentage=Decimal("40"),
                    calculation_base_amount=Decimal("10000.00"),
                    minimum_due_amount=Decimal("1000.00"),
                    currency_code="UAH",
                    payment_date=payment_date,
                    created_by=user.id,
                )

                assert repeated.id == original_advance_id
                with pytest.raises(PayrollAdvanceSourceStateError, match='different request data'):
                    await create_payroll_advance(db,company_id=company.id,payroll_period_id=period.id,
                        employment_contract_id=contract.id,bank_account_id=bank.id,
                        advance_percentage=Decimal('41'),calculation_base_amount=Decimal('10000'),
                        minimum_due_amount=Decimal('3000'),currency_code='UAH',payment_date=payment_date,created_by=user.id)
                from app.services.payroll_register_service import get_payroll_register
                early_report = await get_payroll_register(db,company_id=company.id,payroll_period_id=period.id)
                assert early_report.advances[0].status == 'draft'
                assert early_report.advances[0].amount == Decimal('4000')


                stored = await get_payroll_advance(
                    db,
                    company_id=company.id,
                    payroll_period_id=period.id,
                    employment_contract_id=contract.id,
                )
                assert stored is not None
                assert stored.id == original_advance_id

                advance_rows = (
                    await db.execute(
                        select(PayrollAdvance).where(
                            PayrollAdvance.company_id == company.id,
                            PayrollAdvance.payroll_period_id == period.id,
                            PayrollAdvance.employment_contract_id
                            == contract.id,
                        )
                    )
                ).scalars().all()
                assert len(advance_rows) == 1

                foreign_company = Company(
                    **_required_values(
                        Company,
                        {
                            "name": (
                                "Payroll Advance Foreign "
                                f"{uuid4().hex[:10]}"
                            ),
                        },
                    )
                )
                db.add(foreign_company)
                await db.flush()

                assert (
                    await get_payroll_advance(
                        db,
                        company_id=foreign_company.id,
                        payroll_period_id=period.id,
                        employment_contract_id=contract.id,
                    )
                    is None
                )

                with pytest.raises(PayrollAdvanceNotFoundError):
                    await create_payroll_advance(
                        db,
                        company_id=foreign_company.id,
                        payroll_period_id=period.id,
                        employment_contract_id=contract.id,
                        bank_account_id=bank.id,
                        advance_percentage=Decimal("40"),
                        calculation_base_amount=Decimal("10000.00"),
                        minimum_due_amount=Decimal("1000.00"),
                        currency_code="UAH",
                        payment_date=payment_date,
                        created_by=user.id,
                    )

                journal = await generate_and_post_payroll_advance_journal(
                    db,
                    company_id=company.id,
                    payroll_advance_id=advance.id,
                    created_by=user.id,
                )
                await db.flush()

                assert journal.status == "posted"
                assert journal.entry_date == payment_date
                assert journal.payroll_advance_id == advance.id
                assert journal.payroll_calculation_id is None
                assert journal.payroll_disbursement_id is None
                assert journal.reversal_of_id is None

                from app.models.bank_statement import BankStatement
                from app.models.bank_statement_line import BankStatementLine
                from app.services.payroll_bank_reconciliation_service import reconcile_payroll_advance, unmatch_payroll_advance
                from app.services.accounting_reversal import AccountingReversalError
                from app.services.bank_statement_reconciliation_service import BankStatementReconciliationError
                statement = BankStatement(**_required_values(BankStatement, {
                    'company_id': company.id, 'bank_account_id': bank.id,
                    'external_id': 'advance-statement', 'created_by': user.id}))
                db.add(statement)
                await db.flush()
                bank_statement_line = BankStatementLine(**_required_values(BankStatementLine, {
                    'company_id': company.id, 'bank_account_id': bank.id,
                    'bank_statement_id': statement.id, 'external_line_id': 'advance-line',
                    'amount': Decimal('-4000.00'), 'currency_code': 'UAH'}))
                db.add(bank_statement_line)
                await db.flush()
                match_args = dict(company_id=company.id, payroll_advance_id=advance.id,
                    bank_statement_line_id=bank_statement_line.id, matched_amount=Decimal('4000'),
                    currency_code='UAH', created_by=user.id)
                match = await reconcile_payroll_advance(db, **match_args)
                assert match.payroll_advance_id == advance.id
                assert match.payment_id is None and match.payroll_disbursement_id is None
                assert (await reconcile_payroll_advance(db, **match_args)).id == match.id
                with pytest.raises(BankStatementReconciliationError):
                    await reconcile_payroll_advance(db, **{**match_args, 'matched_amount': Decimal('4001')})
                with pytest.raises(BankStatementReconciliationError):
                    await reconcile_payroll_advance(db, **{**match_args, 'company_id': foreign_company.id})
                with pytest.raises(AccountingReversalError, match='Unmatch'):
                    await reverse_payroll_advance_journal(db, company_id=company.id,
                        payroll_advance_id=advance.id, reversal_date=payment_date, reversed_by=user.id)
                unmatched = await unmatch_payroll_advance(db, company_id=company.id,
                    payroll_advance_id=advance.id, reconciliation_id=match.id, reversed_by=user.id)
                assert unmatched.payroll_advance_id == advance.id
                assert unmatched.reversal_of_id == match.id
                from test_payroll_settlement_migrations import assert_history_preserved
                await assert_history_preserved(db, '13d4a7b8c009_payroll_advance_bank_reconciliation.py')

                original_journal_id = journal.id
                from test_payroll_settlement_migrations import assert_history_preserved
                await assert_history_preserved(db, 'b082b6582130_add_payroll_advance_foundation.py')


                loaded_journal = await get_payroll_advance_journal(
                    db,
                    company_id=company.id,
                    payroll_advance_id=advance.id,
                )
                assert loaded_journal is not None
                assert loaded_journal.id == original_journal_id

                repeated_journal = (
                    await generate_and_post_payroll_advance_journal(
                        db,
                        company_id=company.id,
                        payroll_advance_id=advance.id,
                        created_by=user.id,
                    )
                )
                assert repeated_journal.id == original_journal_id

                originals = (
                    await db.execute(
                        select(JournalEntry).where(
                            JournalEntry.company_id == company.id,
                            JournalEntry.payroll_advance_id == advance.id,
                            JournalEntry.reversal_of_id.is_(None),
                        )
                    )
                ).scalars().all()
                assert len(originals) == 1

                lines = (
                    await db.execute(
                        select(JournalEntryLine)
                        .where(
                            JournalEntryLine.journal_entry_id
                            == original_journal_id
                        )
                        .order_by(JournalEntryLine.line_no)
                    )
                ).scalars().all()

                assert len(lines) == 2

                by_account = {line.account_id: line for line in lines}
                payable_line = by_account[payroll_payable.id]
                bank_line = by_account[bank_gl.id]

                assert Decimal(payable_line.debit) == Decimal("4000.00")
                assert Decimal(payable_line.credit) == Decimal("0.00")
                assert Decimal(bank_line.debit) == Decimal("0.00")
                assert Decimal(bank_line.credit) == Decimal("4000.00")

                total_debit = sum(
                    (Decimal(line.debit) for line in lines),
                    Decimal("0.00"),
                )
                total_credit = sum(
                    (Decimal(line.credit) for line in lines),
                    Decimal("0.00"),
                )
                assert total_debit == Decimal("4000.00")
                assert total_credit == Decimal("4000.00")
                assert total_debit == total_credit

                generic_payment_count = await db.scalar(
                    select(func.count(Payment.id)).where(
                        Payment.company_id == company.id
                    )
                )
                assert generic_payment_count == 0

                payroll_input = PayrollInput(
                    company_id=company.id,
                    payroll_period_id=period.id,
                    employment_contract_id=contract.id,
                    scheduled_minutes=6000,
                    worked_minutes=6000,
                    leave_days=0,
                    sick_days=0,
                    manual_adjustment_amount=Decimal("0.00"),
                    created_by=user.id,
                )
                db.add(payroll_input)
                await db.flush()

                salary_rate = EmployeeSalaryRate(
                    company_id=company.id,
                    employment_contract_id=contract.id,
                    rate_type="hourly",
                    amount=Decimal("100.00"),
                    currency_code="UAH",
                    effective_from=date(2026, 9, 1),
                    effective_to=date(2026, 9, 30),
                    created_by=user.id,
                )
                db.add(salary_rate)
                await db.flush()

                salary_slice = PayrollInputSalarySlice(
                    company_id=company.id,
                    payroll_input_id=payroll_input.id,
                    salary_rate_id=salary_rate.id,
                    salary_rate_type="hourly",
                    salary_rate_amount=Decimal("100.00"),
                    currency_code="UAH",
                    effective_from=date(2026, 9, 1),
                    effective_to=date(2026, 9, 30),
                    scheduled_minutes=6000,
                    worked_minutes=6000,
                )
                db.add(salary_slice)

                period.status = PayrollPeriodStatus.FINALIZED
                period.finalized_by = user.id
                period.finalized_at = datetime(
                    2026,
                    10,
                    1,
                    12,
                    0,
                    tzinfo=UTC,
                )
                await db.flush()

                with pytest.raises(
                    PayrollAdvanceSourceStateError,
                    match="finalized",
                ):
                    # Roll back the deliberately invalid extra contract with its rejected advance.
                    async with db.begin_nested():
                        other_contract = EmploymentContract(
                            **_required_values(
                                EmploymentContract,
                                {
                                    "company_id": company.id,
                                    "employee_id": employee.id,
                                    "contract_number": (
                                        f"PA-FINAL-{uuid4().hex[:10]}"
                                    ),
                                    "contract_type": "standard",
                                    "work_arrangement": "full_time",
                                    "start_date": date(2026, 1, 1),
                                    "end_date": None,
                                    "status": "active",
                                    "created_by": user.id,
                                },
                            )
                        )
                        db.add(other_contract)
                        await db.flush()

                        await create_payroll_advance(
                            db,
                            company_id=company.id,
                            payroll_period_id=period.id,
                            employment_contract_id=other_contract.id,
                            bank_account_id=bank.id,
                            advance_percentage=Decimal("40"),
                            calculation_base_amount=Decimal("10000.00"),
                            minimum_due_amount=Decimal("0.00"),
                            currency_code="UAH",
                            payment_date=payment_date,
                            created_by=user.id,
                        )

                calculation = await calculate_payroll_input(
                    db,
                    company_id=company.id,
                    payroll_input_id=payroll_input.id,
                    calculated_by=user.id,
                )
                await db.flush()

                assert Decimal(calculation.gross_amount) == Decimal("10000.00")

                for component, rate in (
                    (
                        PayrollStatutoryComponent.PERSONAL_INCOME_TAX,
                        Decimal("0.18"),
                    ),
                    (
                        PayrollStatutoryComponent.MILITARY_LEVY,
                        Decimal("0.05"),
                    ),
                    (
                        PayrollStatutoryComponent.UNIFIED_SOCIAL_CONTRIBUTION,
                        Decimal("0.22"),
                    ),
                ):
                    await create_statutory_rate(
                        db,
                        company_id=company.id,
                        component=component,
                        rate=rate,
                        effective_from=date(2026, 1, 1),
                        effective_to=None,
                        actor_user_id=user.id,
                    )

                statutory = await calculate_payroll_statutory_result(
                    db,
                    company_id=company.id,
                    payroll_calculation_id=calculation.id,
                    actor_user_id=user.id,
                )
                await db.flush()

                assert Decimal(statutory.net_amount) == Decimal("7700.00")

                final_payment_date = date(2026, 9, 30)

                with pytest.raises(
                    PayrollDisbursementSourceStateError,
                    match="remaining",
                ):
                    async with db.begin_nested():
                        await create_payroll_disbursement(
                            db,
                            company_id=company.id,
                            payroll_calculation_id=calculation.id,
                            bank_account_id=bank.id,
                            payment_date=final_payment_date,
                            created_by=user.id,
                            amount=Decimal("3700.01"),
                            request_key="advance-overpay",
                        )

                final_disbursement = await create_payroll_disbursement(
                    db,
                    company_id=company.id,
                    payroll_calculation_id=calculation.id,
                    bank_account_id=bank.id,
                    payment_date=final_payment_date,
                    created_by=user.id,
                    amount=Decimal("3700.00"),
                    request_key="advance-final-balance",
                )
                await db.flush()

                assert Decimal(final_disbursement.amount) == Decimal("3700.00")
                assert Decimal(statutory.net_amount) == Decimal("7700.00")

                with pytest.raises(
                    PayrollDisbursementSourceStateError,
                    match="remaining",
                ):
                    async with db.begin_nested():
                        await create_payroll_disbursement(
                            db,
                            company_id=company.id,
                            payroll_calculation_id=calculation.id,
                            bank_account_id=bank.id,
                            payment_date=final_payment_date,
                            created_by=user.id,
                            amount=Decimal("0.01"),
                            request_key="advance-double-payment",
                        )

                reversal_date = date(2026, 9, 30)

                reversal = await reverse_payroll_advance_journal(
                    db,
                    company_id=company.id,
                    payroll_advance_id=advance.id,
                    reversal_date=reversal_date,
                    reversed_by=user.id,
                )
                await db.flush()

                assert reversal.id != original_journal_id
                assert reversal.status == "posted"
                assert reversal.reversal_of_id == original_journal_id
                assert reversal.payroll_advance_id == advance.id
                assert reversal.payroll_calculation_id is None
                assert reversal.payroll_disbursement_id is None

                await db.refresh(journal)
                assert journal.status == "reversed"

                reversal_lines = (
                    await db.execute(
                        select(JournalEntryLine)
                        .where(
                            JournalEntryLine.journal_entry_id == reversal.id
                        )
                        .order_by(JournalEntryLine.line_no)
                    )
                ).scalars().all()

                assert len(reversal_lines) == 2

                reversal_by_account = {
                    line.account_id: line
                    for line in reversal_lines
                }

                reversal_payable = reversal_by_account[payroll_payable.id]
                reversal_bank = reversal_by_account[bank_gl.id]

                assert Decimal(reversal_payable.debit) == Decimal("0.00")
                assert Decimal(reversal_payable.credit) == Decimal("4000.00")
                assert Decimal(reversal_bank.debit) == Decimal("4000.00")
                assert Decimal(reversal_bank.credit) == Decimal("0.00")

                with pytest.raises(PayrollDisbursementSourceStateError, match='remaining'):
                    await create_payroll_disbursement(db,company_id=company.id,
                        payroll_calculation_id=calculation.id,bank_account_id=bank.id,
                        payment_date=date(2026,9,29),created_by=user.id,
                        amount=Decimal('0.01'),request_key='before-advance-reversal')

                restored = await create_payroll_disbursement(
                    db,
                    company_id=company.id,
                    payroll_calculation_id=calculation.id,
                    bank_account_id=bank.id,
                    payment_date=final_payment_date,
                    created_by=user.id,
                    amount=Decimal("4000.00"),
                    request_key="advance-restored-after-reversal",
                )
                await db.flush()

                assert Decimal(restored.amount) == Decimal("4000.00")

                with pytest.raises(
                    PayrollDisbursementSourceStateError,
                    match="remaining",
                ):
                    async with db.begin_nested():
                        await create_payroll_disbursement(
                            db,
                            company_id=company.id,
                            payroll_calculation_id=calculation.id,
                            bank_account_id=bank.id,
                            payment_date=final_payment_date,
                            created_by=user.id,
                            amount=Decimal("0.01"),
                            request_key="advance-restored-overpay",
                        )

                assert Decimal(statutory.net_amount) == Decimal("7700.00")

                payment_count_after_reversal = await db.scalar(
                    select(func.count(Payment.id)).where(
                        Payment.company_id == company.id
                    )
                )
                assert payment_count_after_reversal == 0

                print("PAYROLL ADVANCE 40 PERCENT = 4000.00 PASS")
                print("ADVANCE MINIMUM DUE GUARD = PASS")
                print("ADVANCE IDEMPOTENCY = PASS")
                print("ADVANCE COMPANY ISOLATION = PASS")
                print("FINALIZED PERIOD ADVANCE GUARD = PASS")
                print("ADVANCE GL DEBIT PAYROLL PAYABLE 4000.00 = PASS")
                print("ADVANCE GL CREDIT BANK 4000.00 = PASS")
                print("ADVANCE GL IDEMPOTENCY = PASS")
                print("GENERIC PAYMENT ROWS = 0 PASS")
                print("STATUTORY NET 7700.00 UNCHANGED = PASS")
                print("FINAL PAY AVAILABILITY 3700.00 = PASS")
                print("DOUBLE PAYMENT GUARD = PASS")
                print("ADVANCE REVERSAL PROVENANCE = PASS")
                print("ADVANCE REVERSAL GL = PASS")
                print("AVAILABILITY RESTORED 4000.00 AFTER REVERSAL = PASS")

                await db.rollback()

    finally:
        await engine.dispose()

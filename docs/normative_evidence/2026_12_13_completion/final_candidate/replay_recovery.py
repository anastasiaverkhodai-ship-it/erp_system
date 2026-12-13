"""Additional PostgreSQL acceptance for PSP and simultaneous enforcement."""
from datetime import datetime, timezone, timedelta
from decimal import Decimal as D

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.journal_entry import JournalEntry
from app.models.payroll_deduction import PayrollDeductionInstruction
from app.models.payroll_deduction_legal_evidence import PayrollDeductionLegalEvidence
from app.models.payroll_disbursement import PayrollDisbursement
from app.models.payroll_paid_income import PayrollPaidIncome
from app.models.payroll_psp_recovery import PayrollPSPRecoveryEvent
from app.models.payroll_statutory import PayrollStatutoryResult
from app.services.payroll_deduction_execution_service import active_instructions
from app.services.payroll_disbursement_service import (
    create_payroll_disbursement, PayrollDisbursementSourceStateError,
)
from app.services.payroll_psp_recovery_plan import RecoveryError
from app.services.payroll_psp_recovery_service import recovery_position
from app.services.payroll_tax_policy_correction_source import snapshot_row
from test_payroll_psp_mixed_principal_postgresql import (
    employee_engine, tax_engine, psp_engine, classification_engine, minimum_month_engine,
    recovery_engine, batch_engine, advance_engine, mixed_engine, split_engine,
    seed_batch, collect_batch, PAYDAY,
)
from replay_4df import isolated_target

pytestmark = [pytest.mark.asyncio, pytest.mark.skipif(
    not isolated_target(), reason="Private disposable PostgreSQL socket required")]


async def financial_state(db, company):
    result = {}
    for model in (PayrollStatutoryResult, PayrollDisbursement, PayrollPSPRecoveryEvent,
                  PayrollPaidIncome, JournalEntry):
        rows = list(await db.scalars(select(model).where(model.company_id == company)
                                   .order_by(model.id).execution_options(populate_existing=True)))
        result[model] = [snapshot_row(row) for row in rows]
    return result


async def instrument(db, case, index, active):
    now = datetime.now(timezone.utc)
    first = PAYDAY if active else PAYDAY + timedelta(days=1)
    item = PayrollDeductionInstruction(
        company_id=case.company.id, employment_contract_id=case.contract.id,
        deduction_type="enforcement", method="fixed", fixed_amount=D(100 + index),
        currency_code="UAH", priority=1, effective_from=first, request_key=f"synthetic-claim-{index}",
        created_by=case.creator.id, created_at=now,
    )
    db.add(item)
    await db.flush()
    db.add(PayrollDeductionLegalEvidence(
        company_id=case.company.id, payroll_deduction_instruction_id=item.id,
        legal_category="enforcement_other", document_reference=f"SYNTHETIC tendered order {index}",
        verification_status="verified", verified_by=case.reviewer.id, verified_at=now,
        created_by=case.creator.id, created_at=now,
    ))
    await db.flush()


@pytest.mark.parametrize("effective", [1, 2, 0])
async def test_two_month_debt_and_enforcement(split_engine, effective):
    async with AsyncSession(split_engine, expire_on_commit=False) as db:
        case = await seed_batch(db)
        company, employee, debt = case.company.id, case.employee.id, case.case.id
        for index in range(2):
            await instrument(db, case, index, index < effective)
        await db.commit()
        assert len(await active_instructions(db, company, employee, PAYDAY)) == effective
        assert len(await active_instructions(db, company, employee, PAYDAY + timedelta(days=1))) == 2
        before = await financial_state(db, company)
        assert not before[PayrollPSPRecoveryEvent] and len(before[PayrollPaidIncome]) == 2
        assert len(before[PayrollDisbursement]) == 2 and before[JournalEntry]
        if effective:
            for amount in ("100.00", "100.00", "599.04"):
                with pytest.raises(RecoveryError, match="Combined PSP and other execution claims"):
                    await collect_batch(db, case, amount)
                assert await financial_state(db, company) == before
            with pytest.raises(PayrollDisbursementSourceStateError, match="Outstanding PSP recovery"):
                await create_payroll_disbursement(
                    db, company_id=company, payroll_calculation_id=case.income_id,
                    bank_account_id=case.bank.id, amount=D("3080.00"), payment_date=PAYDAY,
                    created_by=case.creator.id, request_key="SYNTHETIC-no-bypass")
            await db.commit()
        else:
            event = await collect_batch(db, case, "100.00")
            await db.commit()
            assert (await collect_batch(db, case, "100.00")).id == event.id
            payment = await db.get(PayrollDisbursement, event.disbursement_id)
            assert payment.amount == D("2980.00")
    async with AsyncSession(split_engine) as db:
        position = await recovery_position(db, company_id=company, case_id=debt, as_of=PAYDAY)
        after = await financial_state(db, company)
        assert after[PayrollStatutoryResult] == before[PayrollStatutoryResult]
        if effective:
            assert after == before
            assert position[-1].principal_outstanding == D("599.04")
        else:
            assert len(after[PayrollPSPRecoveryEvent]) == 1
            assert len(after[PayrollPaidIncome]) == 3
            assert len(after[PayrollDisbursement]) == 3
            assert len(after[JournalEntry]) > len(before[JournalEntry])
            assert position[-1].principal_outstanding == D("499.04")

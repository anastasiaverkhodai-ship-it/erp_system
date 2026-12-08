"""Native PSP payroll → posted net payments → retained gross-paid source proof."""
import os
from datetime import date
from decimal import Decimal as D
import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from test_employee_foundation import employee_engine
from test_payroll_tax_policy_corrections_postgresql import tax_engine
from test_payroll_psp_claims_postgresql import psp_engine
from test_payroll_psp_monthly_postgresql import seed_month
from test_payroll_psp_financial_integration_postgresql import _prepare_finances
from app.models.payroll_paid_income import PayrollPaidIncome
from app.services.payroll_disbursement_service import reverse_payroll_disbursement_journal
from app.services.payroll_regulatory_4df_paid_income_bridge import load_native_4df_gross_paid,project_native_4df_with_paid_income
from app.services.payroll_regulatory_native_psp_4df import load_native_4df_psp_proof
from app.services.payroll_regulatory_form_fields import FormFieldError
from app.services.payroll_tax_policy_correction_source import source_hash

pytestmark=[pytest.mark.asyncio,pytest.mark.skipif(os.getenv('RUN_POSTGRES_E2E')!='1',reason='Disposable PostgreSQL required')]


@pytest.mark.parametrize('reverse',[False,True])
async def test_real_native_gross_binding_and_proven_zero_preserve_snapshots(psp_engine,reverse):
    async with AsyncSession(psp_engine,expire_on_commit=False) as db:
        case=await seed_month(db,peers=True)
        case.employee.payment_iban='UA213223130000026007233566001'
        await _prepare_finances(db,case)
        retained={row.id:row.snapshot_json for row in (await db.scalars(select(PayrollPaidIncome).where(
            PayrollPaidIncome.company_id==case.company.id))).all()}
        assert len(retained)==2
        if reverse:
            for payment in case.payments:
                await reverse_payroll_disbursement_journal(db,company_id=case.company.id,payroll_disbursement_id=payment.id,
                    reversal_date=date(2026,9,30),reversed_by=case.creator.id)
            await db.commit()
        ids=[calc.id for calc in case.calculations]
        membership={case.employee.id:ids}
        result=await load_native_4df_gross_paid(db,company_id=case.company.id,reporting_month='2026-09',
            calculation_ids_by_employee=membership)
        assert D(result['totals'][case.employee.id])==D('0' if reverse else '4000')
        assert len(result['employee_sources'][case.employee.id])==(0 if reverse else 2)
        assert result['official_generation']=='BLOCKED'
        if not reverse:
            assert sum(payment.amount for payment in case.payments)==D('3379.52')
            assert {row['snapshot_id'] for row in result['employee_sources'][case.employee.id]}==set(retained)
            with pytest.raises(FormFieldError,match='Unprojected'):
                await load_native_4df_gross_paid(db,company_id=case.company.id,reporting_month='2026-09',
                    calculation_ids_by_employee={case.employee.id:ids[:1]})
        with pytest.raises(FormFieldError,match='ownership'):
            await load_native_4df_gross_paid(db,company_id=case.company.id,reporting_month='2026-09',
                calculation_ids_by_employee={case.employee.id+999999:ids})
        native=await load_native_4df_psp_proof(db,company_id=case.company.id,employee_id=case.employee.id,
            payroll_period_id=case.period.id,income_month='2026-09',calculation_ids=ids)
        # Upstream identity/classification/remittance values are clearly candidate
        # fixture data here; the financial gross-paid binding under test is real.
        group=dict(company_id=case.company.id,payroll_period_id=case.period.id,employee_id=case.employee.id,
            income_month='2026-09',payroll_calculation_ids=ids,reviewed_category_code='101',
            gross_accrued='4000.00',pit_accrued='420.48',levy_accrued='200.00',pit_remitted='0.00',levy_remitted='0.00',
            source_fingerprint=source_hash(native),taxpayer_identity=dict(tax_number='0012345678',
                evidence_reference='SYNTHETIC upstream identity candidate',reviewed_by=case.reviewer.id))
        packet=await project_native_4df_with_paid_income(db,company_id=case.company.id,payroll_period_id=case.period.id,
            income_month='2026-09',financial_groups=[group],psp_proofs=[native])
        assert packet['rows'][0]['values']['gross_paid']==('0.00' if reverse else '4000.00')
        assert packet['rows'][0]['provenance']['gross_payment_source_status']=='NATIVE_FINANCIAL_ATTRIBUTION_VERIFIED'
        assert 'PERSISTED_GROSS_PAYMENT_SOURCE_BINDING' not in packet['unresolved_dependencies']
        assert packet['statutory_mapping_approved'] is False
        for key,value in retained.items():assert (await db.get(PayrollPaidIncome,key)).snapshot_json==value
        assert not db.new and not db.dirty and not db.deleted
        await db.commit()
        assert result==await load_native_4df_gross_paid(db,company_id=case.company.id,reporting_month='2026-09',
            calculation_ids_by_employee=membership)

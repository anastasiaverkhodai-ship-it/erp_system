"""Read-only projection from real isolated native PSP financial results.

All documents/people are SYNTHETIC. These tests do not confer legal approval.
"""
import os
from copy import deepcopy
from decimal import Decimal as D
import pytest
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy import select
from test_employee_foundation import employee_engine
from test_payroll_tax_policy_corrections_postgresql import tax_engine
from test_payroll_psp_claims_postgresql import psp_engine,doc,register_claim,approve
from test_payroll_psp_monthly_postgresql import seed_month,assess
from app.models.payroll_psp import PayrollPSPMonthlyDecision as Decision,PayrollCalculationPSPBinding as Binding
from app.models.payroll_statutory import PayrollStatutoryResult as Result,PayrollStatutoryResultLine as Line
from app.services.payroll_regulatory_native_psp_4df import load_native_4df_psp_proof
from app.services.payroll_regulatory_form_fields import FormFieldError
from app.services.payroll_tax_policy_correction_source import snapshot_row

pytestmark=[pytest.mark.asyncio,pytest.mark.skipif(os.getenv('RUN_POSTGRES_E2E')!='1',reason='Disposable PostgreSQL required')]


async def history(db,company_id):
    return {model.__tablename__:[snapshot_row(row) for row in (await db.scalars(select(model)
        .where(model.company_id==company_id).order_by(model.id))).all()]
        for model in (Decision,Binding,Result,Line)}


@pytest.mark.parametrize('claim_kind',['base','combined','none'])
async def test_native_psp_projection_reads_complete_immutable_peer_results(psp_engine,claim_kind):
    async with AsyncSession(psp_engine,expire_on_commit=False) as db:
        case=await seed_month(db,peers=True,claim=claim_kind=='base')
        if claim_kind=='combined':
            application=await doc(db,case)
            first=await doc(db,case,kind='birth_or_parentage_or_foreign_age',subject='child-a')
            second=await doc(db,case,kind='birth_or_parentage_or_foreign_age',subject='child-b')
            medical=await doc(db,case,kind='child_under16_moh_conclusion',subject='child-b')
            request=await register_claim(db,case,application,threshold=True,
                grounds=[dict(category='children_two_plus'),dict(category='disabled_child')],
                children=[dict(key='child-a',born_on='2016-01-03',relationship='parent',
                    was_maintained_in_eligible_period=True,disabled_during_eligible_period=False,document_ids=[first.id]),
                    dict(key='child-b',born_on='2018-01-03',relationship='parent',
                    was_maintained_in_eligible_period=True,disabled_during_eligible_period=True,document_ids=[second.id,medical.id])])
            await approve(db,case,request)
            await db.commit()
        for calc in case.calculations:
            await assess(db,case,calc)
        await db.commit()
        before=await history(db,case.company.id)
        args=dict(company_id=case.company.id,employee_id=case.employee.id,payroll_period_id=case.period.id,
            income_month='2026-09',calculation_ids=[calc.id for calc in case.calculations])
        proof=await load_native_4df_psp_proof(db,**args)
        assert proof['candidate_codes']=={'base':['01'],'combined':['02','04'],'none':[]}[claim_kind]
        assert D(proof['gross_accrued'])==D('4000')
        assert D(proof['benefit_applied'])=={'base':D('1664'),'combined':D('4000'),'none':D('0')}[claim_kind]
        assert D(proof['pit_accrued'])=={'base':D('420.48'),'combined':D('0'),'none':D('720')}[claim_kind]
        assert len(proof['statutory_result_ids'])==2 and len(proof['pit_line_ids'])==2
        assert proof['official_generation']=='BLOCKED' and proof['mapping_status']=='PENDING_APPROVAL'
        assert 'content_bytes' not in repr(proof) and 'SYNTHETIC TEST DOCUMENT' not in repr(proof)
        for patch in (dict(calculation_ids=args['calculation_ids'][:1]),dict(employee_id=case.employee.id+9999),
                      dict(company_id=case.company.id+9999),dict(income_month='2026-10')):
            with pytest.raises(FormFieldError):await load_native_4df_psp_proof(db,**{**args,**patch})
        assert before==await history(db,case.company.id)
        assert not db.new and not db.dirty and not db.deleted
        await db.commit()
        assert proof==await load_native_4df_psp_proof(db,**args)


async def test_native_psp_projection_does_not_finish_missing_peer_taxes(psp_engine):
    async with AsyncSession(psp_engine,expire_on_commit=False) as db:
        case=await seed_month(db,peers=True)
        await assess(db,case,case.calculations[0]);await db.commit()
        before=await history(db,case.company.id)
        with pytest.raises(FormFieldError,match='Complete retained statutory'):
            await load_native_4df_psp_proof(db,company_id=case.company.id,employee_id=case.employee.id,
                payroll_period_id=case.period.id,income_month='2026-09',calculation_ids=[row.id for row in case.calculations])
        assert before==await history(db,case.company.id)

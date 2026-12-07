"""Atomic peer rederivation for excluded periods and documented minimum wages."""
import os
from copy import deepcopy
from datetime import date
from decimal import Decimal as D
import pytest
from sqlalchemy import select,text
from sqlalchemy.ext.asyncio import AsyncSession
from test_employee_foundation import employee_engine
from test_payroll_sick_contract_evidence_correction_postgresql import setup,financialize
from test_payroll_internal_sick_salary_postgresql import additional_first_day_job
from test_payroll_sick_correction_preview_postgresql import changed_evidence,install_revision_guards
from test_payroll_correction_basis_postgresql import protect
from test_payroll_short_insurance_earnings_postgresql import document
from app.models.employment_contract import EmploymentContract
from app.models.leave_request import LeaveRequest
from app.models.employee_salary_rate import EmployeeSalaryRate
from app.models.payroll_insurance_evidence import PayrollInsuranceEvidence
from app.models.payroll_opening import PayrollEarningsHistory
from app.models.payroll_sick_leave import PayrollSickLeaveCalculation as Sick
from app.schemas.payroll_insurance_evidence import InsuranceEvidenceCreate
from app.schemas.payroll_opening import PayrollEarningsHistoryInput
from app.services.payroll_opening_service import import_earnings_history
from app.services.payroll_insurance_evidence_service import create_insurance_evidence,review_insurance_evidence
from app.services.payroll_sick_history_service import calculate_sick_from_history
from app.services.payroll_sick_correction_application_service import apply_unlinked_sick_correction,apply_sick_correction
from app.services.payroll_internal_sick_salary_service import validate_internal_salary_snapshot
from app.services.payroll_sick_leave_service import PayrollSickLeaveDerivationError
pytestmark=[pytest.mark.asyncio,pytest.mark.skipif(os.getenv('RUN_POSTGRES_E2E')!='1',reason='Isolated PostgreSQL required')]

@pytest.mark.parametrize('minimum',[False,True])
@pytest.mark.parametrize('financial',[False,True])
async def test_reviewed_peer_basis_is_rederived_before_any_replacement(employee_engine,minimum,financial):
    if financial:
        await install_revision_guards(employee_engine);await protect(employee_engine)
    async with AsyncSession(employee_engine,expire_on_commit=False) as db:
        company,user,peer,own,p1,p2,mapping,request=await setup(db)
        primary=await db.get(EmploymentContract,peer.employment_contract_id)
        leave=await db.get(LeaveRequest,own.leave_request_id)
        b,rate,certificate=await additional_first_day_job(db,company,user,primary,leave)
        b.start_date=date(2025,1,1);rate.effective_from=b.start_date
        histories=list((await db.scalars(select(PayrollEarningsHistory).where(PayrollEarningsHistory.employment_contract_id==own.employment_contract_id))).all())
        for h in histories:
            await import_earnings_history(db,company_id=company.id,contract_id=b.id,created_by=user.id,
                data=PayrollEarningsHistoryInput(month=h.month,cutover_date=date(2026,9,1),gross_amount=0,
                    vacation_earnings=0,sick_earnings=0,vacation_days=0,sick_days=0,source_reference='SYNTHETIC excluded peer history'))
        old=await db.get(PayrollInsuranceEvidence,own.insurance_evidence_id)
        values={name:deepcopy(getattr(old,name)) for name in InsuranceEvidenceCreate.model_fields}
        values['request_key']='excluded-peer-original'
        values['excluded_reference']['employment_contract_id']=b.id
        if minimum:
            await db.delete(rate);await db.flush()
            values['minimum_salary']=dict(employment_contract_id=b.id,reason='salary_rate_not_established',
                effective_from=date(2026,1,1),work_fraction='0.5',salary_policy_document=document(leave.start_date),
                work_fraction_document=document(leave.start_date))
        proof=await create_insurance_evidence(db,company_id=company.id,data=InsuranceEvidenceCreate(**values),created_by=user.id)
        await review_insurance_evidence(db,company_id=company.id,evidence_id=proof.id,reviewed_by=p2.reviewed_by,approved=True)
        other=await calculate_sick_from_history(db,company_id=company.id,leave_request_id=certificate.id,insurance_evidence_id=proof.id,calculated_by=user.id)
        p3=await changed_evidence(db,company,dict(insurance_evidence_id=proof.id))
        mapping[b.id]=p3.id
        own_rate=await db.scalar(select(EmployeeSalaryRate).where(EmployeeSalaryRate.employment_contract_id==own.employment_contract_id))
        own_rate.amount=D('18264')
        if not minimum:rate.amount=D('12176')
        await db.flush()
        original=[deepcopy(x.insurance_assessment) for x in (peer,own,other)]
        if financial:
            await financialize(db,company,user,(peer,own,other))
            args=dict(company_id=company.id,original_sick_id=own.id,insurance_evidence_id=p2.id,
                correction_date=date(2026,10,31),request_key='reviewed-peer-finance',reason=request.reason,
                actor_id=p2.reviewed_by,insurance_evidence_by_contract=mapping)
            apply=apply_sick_correction
        else:
            args=dict(company_id=company.id,correction_id=request.id,correction_date=date(2026,10,31),reviewed_by=p2.reviewed_by,insurance_evidence_by_contract=mapping)
            apply=apply_unlinked_sick_correction
        app=await apply(db,**args)
        assert (await apply(db,**args)).id==app.id
        a_new=await db.get(Sick,app.source_replacements[str(own.id)])
        b_new=await db.get(Sick,app.source_replacements[str(other.id)])
        assert a_new.sick_pay_amount==2100
        assert b_new.sick_pay_amount==(D('497.14') if minimum else 1400)
        expected=D(80)+D(600)+(D('4323.50')/D('30.44') if minimum else D(400))
        for row in (a_new,b_new):
            assert D(row.insurance_assessment['internal_salary_basis']['combined_average'])==expected
        snapshot=a_new.insurance_assessment['internal_salary_basis']
        rebuilt=next(x for x in snapshot['other_jobs'] if x['contract_id']==b.id)
        assert rebuilt['source_kind']=='reviewed_correction_basis'
        assert rebuilt['original_calculation_id']==other.id and rebuilt['insurance_evidence_id']==p3.id
        assert rebuilt['basis']['basis_method']==('documented_no_earnings_minimum_wage' if minimum else 'documented_no_earnings_monthly_salary')
        invalid=deepcopy(snapshot)
        next(x for x in invalid['other_jobs'] if x['contract_id']==b.id)['basis']['eligible_earnings']='1'
        with pytest.raises(PayrollSickLeaveDerivationError):
            validate_internal_salary_snapshot(invalid,basis=dict(eligible_earnings=a_new.eligible_earnings,
                eligible_days=a_new.eligible_days,limit_reference_end=date(2026,8,31)),contract_id=a_new.employment_contract_id,case_start=leave.start_date)
        assert [x.insurance_assessment for x in (peer,own,other)]==original
        await db.execute(text('SET CONSTRAINTS ALL IMMEDIATE'))
        company_id=company.id;await db.rollback()
        assert await db.scalar(text('SELECT count(*) FROM companies WHERE id=:id'),{'id':company_id})==0


async def test_rebuilt_peer_applies_the_same_monthly_caps_as_its_payable_calculation(employee_engine):
    from test_payroll_internal_sick_salary_postgresql import internal_setup
    from app.services.payroll_sick_first_day_service import first_day_salary_basis
    from app.services.payroll_internal_sick_salary_service import internal_salary_basis
    async with AsyncSession(employee_engine,expire_on_commit=False) as db:
        company,user,primary,secondary,rate,leave,_,args=await internal_setup(db,primary_calculated=False)
        history=await db.scalar(select(PayrollEarningsHistory).where(PayrollEarningsHistory.employment_contract_id==primary.id).order_by(PayrollEarningsHistory.month).limit(1))
        history.gross_amount=history.sick_earnings=D('200000');await db.flush()
        original_leave=await db.scalar(select(LeaveRequest).where(LeaveRequest.employment_contract_id==primary.id,LeaveRequest.leave_type=='sick'))
        peer=await calculate_sick_from_history(db,**dict(args,leave_request_id=original_leave.id))
        basis=await first_day_salary_basis(db,company_id=company.id,contract=secondary,case_start=leave.start_date,limited=False)
        snapshot=await internal_salary_basis(db,company_id=company.id,contract=secondary,basis=basis,case_start=leave.start_date,
            benefit_case=peer.benefit_case_code,rule_code=peer.rule_code,correction_source_ids=(peer.id,),correction_evidence_ids={peer.id:peer.insurance_evidence_id})
        rebuilt=snapshot['other_jobs'][0]
        assert D(rebuilt['eligible_earnings'])==peer.eligible_earnings
        assert D(rebuilt['eligible_days'])==peer.eligible_days
        assert D(snapshot['combined_average'])==D(500)+peer.eligible_earnings/peer.eligible_days
        source=next(x for x in rebuilt['basis']['sources'] if x['source_id']==history.id)
        assert D(source['earnings_amount'])==160000
        assert history.sick_earnings==200000

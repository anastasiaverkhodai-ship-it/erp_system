"""Atomic corrections retain each contract's reviewed evidence and old records."""
import os
from datetime import date
from decimal import Decimal as D
import pytest
from sqlalchemy import select,func
from sqlalchemy.ext.asyncio import AsyncSession
from test_employee_foundation import employee_engine
from test_payroll_internal_sick_salary_postgresql import internal_setup
from test_payroll_sick_correction_preview_postgresql import changed_evidence, install_revision_guards
from test_payroll_correction_basis_postgresql import protect
from app.models.payroll_sick_leave import PayrollSickLeaveCalculation as Sick
from app.models.payroll_insurance_evidence import PayrollInsuranceEvidence
from app.models.payroll_sick_correction_application import PayrollSickCorrectionApplication
from app.services.payroll_sick_history_service import calculate_sick_from_history
from app.services.payroll_sick_leave_service import PayrollSickLeaveConflictError
from app.services.payroll_sick_correction_service import request_sick_correction
from app.services.payroll_sick_correction_application_service import apply_unlinked_sick_correction,apply_sick_correction
pytestmark=[pytest.mark.asyncio,pytest.mark.skipif(os.getenv('RUN_POSTGRES_E2E')!='1',reason='Isolated PostgreSQL required')]

async def setup(db):
    company,user,primary,secondary,rate,leave,peer,args=await internal_setup(db,excluded=True)
    own=await calculate_sick_from_history(db,**args)
    primary_proof=await changed_evidence(db,company,dict(args,insurance_evidence_id=peer.insurance_evidence_id))
    secondary_proof=await changed_evidence(db,company,args)
    mapping={primary.id:primary_proof.id,secondary.id:secondary_proof.id}
    request=await request_sick_correction(db,company_id=company.id,original_calculation_id=own.id,
        insurance_evidence_id=secondary_proof.id,request_key='contract-proof-correction',
        reason='SYNTHETIC independently reviewed contract-specific correction',requested_by=user.id)
    return company,user,peer,own,primary_proof,secondary_proof,mapping,request

async def test_unlinked_contract_proofs_are_preserved_atomically(employee_engine):
    async with AsyncSession(employee_engine,expire_on_commit=False) as db:
        company,user,peer,own,p1,p2,mapping,request=await setup(db)
        args=dict(company_id=company.id,correction_id=request.id,correction_date=date(2026,10,31),reviewed_by=p2.reviewed_by,
            insurance_evidence_by_contract=mapping)
        application=await apply_unlinked_sick_correction(db,**args)
        replacements={old:await db.get(Sick,new) for old,new in application.source_replacements.items()}
        assert replacements[str(peer.id)].insurance_evidence_id==p1.id
        assert replacements[str(own.id)].insurance_evidence_id==p2.id
        assert replacements[str(peer.id)].sick_pay_amount==280
        assert replacements[str(own.id)].sick_pay_amount==1750
        assert peer.sick_pay_amount==560 and own.sick_pay_amount==3500
        assert (await apply_unlinked_sick_correction(db,**dict(args,insurance_evidence_by_contract=dict(reversed(list(mapping.items())))))).id==application.id
        with pytest.raises(PayrollSickLeaveConflictError,match='map differs'):
            await apply_unlinked_sick_correction(db,**dict(args,insurance_evidence_by_contract={k:p2.id for k in mapping}))
        company_id=company.id;await db.rollback()
        from app.models.company import Company
        assert await db.get(Company,company_id) is None

@pytest.mark.parametrize('defect',['missing','extra','wrong_target','swapped','unreviewed','wrong_case','bool_id','no_map'])
async def test_invalid_contract_proofs_leave_all_sources_unchanged(employee_engine,defect):
    async with AsyncSession(employee_engine,expire_on_commit=False) as db:
        company,user,peer,own,p1,p2,mapping,request=await setup(db)
        if defect=='missing':mapping.pop(peer.employment_contract_id)
        if defect=='extra':mapping[999999]=p1.id
        if defect=='wrong_target':mapping[own.employment_contract_id]=p1.id
        if defect=='swapped':mapping[peer.employment_contract_id]=p2.id
        if defect=='bool_id':mapping[peer.employment_contract_id]=True
        if defect=='unreviewed':
            pending=await changed_evidence(db,company,dict(insurance_evidence_id=peer.insurance_evidence_id),reviewed=False)
            mapping[peer.employment_contract_id]=pending.id
        if defect=='wrong_case':p1.case_start=date(2026,8,1);await db.flush()
        if defect=='no_map':mapping=None
        before=await db.scalar(select(func.count()).select_from(Sick))
        with pytest.raises(ValueError):
            await apply_unlinked_sick_correction(db,company_id=company.id,correction_id=request.id,
                correction_date=date(2026,10,31),reviewed_by=p2.reviewed_by,insurance_evidence_by_contract=mapping)
        assert await db.scalar(select(func.count()).select_from(Sick))==before
        assert await db.scalar(select(func.count()).select_from(PayrollSickCorrectionApplication))==0
        assert request.status=='pending_review'

async def financialize(db,company,user,sources):
    from test_payroll_sick_payroll_revision_postgresql import payroll_for_sick
    from app.models.payroll import PayrollPeriod
    from app.models.account import Account
    from app.models.accounting_period import AccountingPeriod
    from app.models.payroll_statutory import PayrollStatutoryComponent as Component
    from app.services.payroll_statutory_service import create_statutory_rate,calculate_payroll_statutory_result
    from app.services.payroll_accounting_service import generate_and_post_payroll_journal_entry
    for component,rate in [(Component.PERSONAL_INCOME_TAX,D('.18')),(Component.MILITARY_LEVY,D('.05')),(Component.UNIFIED_SOCIAL_CONTRIBUTION,D('.22'))]:
        await create_statutory_rate(db,company_id=company.id,component=component,rate=rate,effective_from=date(2026,1,1),effective_to=None,actor_user_id=user.id)
    for number in (9,10):
        db.add(AccountingPeriod(company_id=company.id,year=2026,month=number,start_date=date(2026,number,1),end_date=date(2026,number,30 if number==9 else 31),status='open',is_locked=False))
    for code in ('92','94','378','66','64','65'):
        kind='asset' if code=='378' else 'expense' if code in ('92','94') else 'liability'
        db.add(Account(company_id=company.id,code=code,name='SYNTHETIC '+code,account_type=kind,normal_balance='credit' if kind=='liability' else 'debit',is_postable=True,is_system=True,is_active=True))
    await db.flush()
    result=[];period=None
    for source in sources:
        calc=await payroll_for_sick(db,company,source,user.id,existing_period=period)
        period=await db.get(PayrollPeriod,calc.payroll_period_id)
        result.append(calc)
    posted=[]
    for calc in result:
        await calculate_payroll_statutory_result(db,company_id=company.id,payroll_calculation_id=calc.id,actor_user_id=user.id)
        journal=await generate_and_post_payroll_journal_entry(db,company_id=company.id,payroll_calculation_id=calc.id,created_by=user.id)
        posted.append((calc,journal))
    return posted

async def test_financial_correction_uses_each_reviewed_contract_packet(employee_engine):
    from app.models.payroll_sick_correction_application import PayrollSickPayrollRevision
    await install_revision_guards(employee_engine)
    await protect(employee_engine)
    async with AsyncSession(employee_engine,expire_on_commit=False) as db:
        company,user,peer,own,p1,p2,mapping,request=await setup(db)
        originals=await financialize(db,company,user,(peer,own))
        from app.models.account import Account
        from app.models.bank_account import BankAccount
        from app.models.employee import Employee
        from app.models.employment_contract import EmploymentContract
        from app.services.payroll_disbursement_service import create_payroll_disbursement,generate_and_post_payroll_disbursement_journal
        bank_account=Account(company_id=company.id,code='311',name='SYNTHETIC bank',account_type='asset',normal_balance='debit',is_postable=True,is_system=True,is_active=True)
        db.add(bank_account);await db.flush()
        bank=BankAccount(company_id=company.id,name='SYNTHETIC payroll bank',account_number='synthetic-contract-correction',currency_code='UAH',accounting_account_id=bank_account.id,is_active=True)
        db.add(bank)
        contract=await db.get(EmploymentContract,peer.employment_contract_id)
        employee=await db.get(Employee,contract.employee_id)
        employee.payment_iban='UA213223130000026007233566001';await db.flush()
        payout=await create_payroll_disbursement(db,company_id=company.id,payroll_calculation_id=originals[0][0].id,
            bank_account_id=bank.id,payment_date=date(2026,9,30),created_by=user.id,amount=D('100'),request_key='before-contract-correction')
        payment=await generate_and_post_payroll_disbursement_journal(db,company_id=company.id,payroll_disbursement_id=payout.id,created_by=user.id)
        args=dict(company_id=company.id,original_sick_id=own.id,insurance_evidence_id=p2.id,
            insurance_evidence_by_contract=mapping,correction_date=date(2026,10,31),request_key='financial-contract-proof',
            reason='SYNTHETIC independently reviewed contract-specific correction',actor_id=user.id)
        application=await apply_sick_correction(db,**args)
        assert len(application.payroll_calculation_ids)==2 and len(application.source_replacements)==2
        for source,proof in ((peer,p1),(own,p2)):
            replacement=await db.get(Sick,application.source_replacements[str(source.id)])
            assert replacement.insurance_evidence_id==proof.id and replacement.supersedes_id==source.id
            assert replacement.sick_pay_amount==source.sick_pay_amount/2
        revisions=list((await db.scalars(select(PayrollSickPayrollRevision).where(PayrollSickPayrollRevision.application_id==application.id))).all())
        assert len(revisions)==2 and all(r.net_delta<0 for r in revisions)
        assert all(journal.status=='posted' for _,journal in originals)
        assert payment.status=='posted' and payout.amount==100
        assert payout.payroll_calculation_id==originals[0][0].id and payout.cancelled_at is None and payout.reversed_on is None
        assert (await apply_sick_correction(db,**args)).id==application.id
        with pytest.raises(ValueError,match='different sick correction'):
            await apply_sick_correction(db,**dict(args,insurance_evidence_by_contract={k:p2.id for k in mapping}))

async def test_failure_after_first_replacement_rolls_back_whole_case(employee_engine,monkeypatch):
    import app.services.payroll_sick_correction_application_service as service
    await install_revision_guards(employee_engine)
    await protect(employee_engine)
    async with AsyncSession(employee_engine,expire_on_commit=False) as db:
        company,user,peer,own,p1,p2,mapping,request=await setup(db)
        await financialize(db,company,user,(peer,own))
        company_id=company.id;own_id=own.id;p2_id=p2.id;user_id=user.id
        before=await db.scalar(select(func.count()).select_from(Sick))
        original=service.materialize_sick_replacement;calls=[]
        async def fail_second(*args,**kwargs):
            calls.append(kwargs['original_calculation_id'])
            if len(calls)==2:raise RuntimeError('SYNTHETIC second-source failure')
            return await original(*args,**kwargs)
        monkeypatch.setattr(service,'materialize_sick_replacement',fail_second)
        with pytest.raises(RuntimeError,match='second-source failure'):
            await apply_sick_correction(db,company_id=company_id,original_sick_id=own_id,insurance_evidence_id=p2_id,
                insurance_evidence_by_contract=mapping,correction_date=date(2026,10,31),request_key='atomic-contract-proof',
                reason='SYNTHETIC independently reviewed contract-specific correction',actor_id=user_id)
        assert len(calls)==2
        assert await db.scalar(select(func.count()).select_from(Sick))==before
        assert await db.scalar(select(func.count()).select_from(PayrollSickCorrectionApplication))==0

async def test_http_contract_map_accepts_json_keys_but_not_boolean_evidence():
    from pydantic import ValidationError
    from app.schemas.payroll_sick_correction_application import SickCorrectionApply
    values=dict(original_sick_id=1,insurance_evidence_id=2,correction_date='2026-10-31',request_key='test-map',reason='SYNTHETIC reviewed correction')
    assert SickCorrectionApply(**values,insurance_evidence_by_contract={'3':4}).insurance_evidence_by_contract=={3:4}
    with pytest.raises(ValidationError):SickCorrectionApply(**values,insurance_evidence_by_contract={'3':True})

from payroll_migrated_evidence_fixtures import migrated_evidence_engine
@pytest.mark.parametrize('migrated_evidence_engine',['contract_insurance_correction'],indirect=True)
async def test_contract_correction_runs_with_real_runtime_role(migrated_evidence_engine):
    from sqlalchemy import text
    async with AsyncSession(migrated_evidence_engine,expire_on_commit=False) as db:
        company,user,peer,own,p1,p2,mapping,request=await setup(db)
        assert await db.scalar(text('SELECT current_user'))=='erp_user'
        application=await apply_unlinked_sick_correction(db,company_id=company.id,correction_id=request.id,
            correction_date=date(2026,10,31),reviewed_by=p2.reviewed_by,insurance_evidence_by_contract=mapping)
        assert len(application.source_replacements)==2
        await db.execute(text('SET CONSTRAINTS ALL IMMEDIATE'))
        for source,proof in ((peer,p1),(own,p2)):
            replacement=await db.get(Sick,application.source_replacements[str(source.id)])
            assert replacement.insurance_evidence_id==proof.id and replacement.sick_pay_amount==source.sick_pay_amount/2
        company_id=company.id;await db.rollback()
        assert await db.scalar(text('SELECT count(*) FROM companies WHERE id=:id'),{'id':company_id})==0

"""SYNTHETIC native documents and actual source guards; not normative approval."""
import os
from copy import deepcopy
from datetime import date
from decimal import Decimal as D
from types import SimpleNamespace as Row
from uuid import uuid4
from unittest.mock import patch
import pytest
import pytest_asyncio
from alembic import op
from sqlalchemy import select,text,func,update
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession
from test_employee_foundation import employee_engine
from test_payroll_tax_policy_corrections_postgresql import tax_engine,_install_guard_migration,_rows,HISTORY_MODELS
from test_payroll_psp_claims_postgresql import psp_engine,doc,register_claim,approve
from test_payroll_minimum_wage_month_corrections_postgresql import minimum_month_engine
from test_payroll_dated_employee_statutory_postgresql import setup
from test_payroll_income_dates_postgresql import install_income_guards
from test_payroll_psp_tax_corrections_postgresql import financial_setup
from app.models.user import User
from app.models.payroll import PayrollCalculationLine as Line
from app.models.payroll_psp import PayrollPSPMonthlyDecision as Decision,PayrollCalculationPSPBinding as Binding
from app.models.payroll_statutory import PayrollStatutoryResult as Result,PayrollStatutoryResultLine as TaxLine
from app.schemas.payroll_income_dates import IncomeDateRequestCreate
from app.services.payroll_income_dates_service import request_income_dates,approve_income_dates
from app.services.payroll_statutory_service import calculate_payroll_statutory_result
from app.services.payroll_tax_policy_correction_source import source_hash
from app.services.payroll_tax_policy_correction_service import request_tax_policy_correction,apply_tax_policy_correction
from app.schemas.payroll_tax_policy_correction import TaxPolicyCorrectionCreate
from app.models.payroll_income_classification import PayrollIncomeClassificationRequest as Request,PayrollIncomeClassificationReview as Review
from app.services.payroll_income_classification_service import request_income_classification,review_income_classification,approved_income_classification
from app.services.payroll_income_classification_proof import IncomeClassificationError

pytestmark=[pytest.mark.asyncio,pytest.mark.skipif(os.getenv('RUN_POSTGRES_E2E')!='1',reason='Disposable PostgreSQL required')]
MIGRATION='p13incomecls261208_reviewed_income_classification.py'


@pytest_asyncio.fixture
async def classification_engine(minimum_month_engine):
    await install_income_guards(minimum_month_engine)
    execute=op.execute
    def isolated(statement,*args,**kwargs):
        sql=str(statement).strip()
        # Current metadata already owns these exact new tables. ACL acceptance
        # belongs to the actual migrated runtime role, not the metadata owner.
        if sql.startswith(('CREATE TABLE payroll_income_classification_requests',
                           'CREATE TABLE payroll_income_classification_reviews')):return None
        if sql.startswith('DO $$ BEGIN IF EXISTS') and 'GRANT SELECT,INSERT ON payroll_income_classification_requests' in sql:return None
        return execute(statement,*args,**kwargs)
    with patch.object(op,'execute',isolated):await _install_guard_migration(minimum_month_engine,MIGRATION)
    yield minimum_month_engine


async def seed(db,*,amount=-1000,dated=True,claim=False):
    company,user,employee,contract,calc=await setup(db,adjustment=amount)
    reviewer=User(email=uuid4().hex+'@example.invalid',password_hash='SYNTHETIC',first_name='Independent',last_name='Reviewer',is_active=True)
    db.add(reviewer);await db.flush()
    line=await db.scalar(select(Line).where(Line.company_id==company.id,Line.payroll_calculation_id==calc.id,Line.line_type=='manual_adjustment'))
    case=Row(company=company,creator=user,employee=employee,contract=contract,reviewer=reviewer,line=line,calculations=[calc])
    case.days=[dict(income_date=date(2026,9,10),amount=D(amount)*D('.4')),dict(income_date=date(2026,9,20),amount=D(amount)*D('.6'))]
    if dated:
        request=await request_income_dates(db,company_id=company.id,actor_id=user.id,data=IncomeDateRequestCreate(
            line_id=line.id,request_key='SYNTHETIC-DATES',document_reference='SYNTHETIC actual reviewed earning dates',dates=case.days))
        case.date_request=request
        case.date_approval=await approve_income_dates(db,company_id=company.id,request_id=request.id,actor_id=reviewer.id)
    if claim:
        application=await doc(db,case);children=[]
        for i in range(5):
            key='SYNTHETIC-child-'+str(i)
            birth=await doc(db,case,kind='birth_or_parentage_or_foreign_age',subject=key)
            children.append(dict(key=key,born_on='2016-01-03',relationship='parent',was_maintained_in_eligible_period=True,
                disabled_during_eligible_period=False,document_ids=[birth.id]))
        case.claim=await register_claim(db,case,application,grounds=[dict(category='children_two_plus')],children=children,threshold=True)
        await approve(db,case,case.claim)
    return case


def body(case,*,dated=True):
    return dict(line_id=case.line.id,request_key='SYNTHETIC-CLASSIFICATION',classification='ordinary_salary',
        document_reference='SYNTHETIC retained wage correction order verified independently',dates=None if dated else case.days)


async def classify(db,case,*,dated=True):
    request=await request_income_classification(db,company_id=case.company.id,data=body(case,dated=dated),actor_id=case.creator.id)
    review=await review_income_classification(db,company_id=case.company.id,request_id=request.id,actor_id=case.reviewer.id)
    return request,review


@pytest.mark.parametrize('dated',[False,True])
@pytest.mark.parametrize('amount,net',[(1000,'19207.60'),(-1000,'17667.60')])
async def test_signed_reviewed_wages_apply_actual_native_psp_with_inline_or_existing_dates(classification_engine,dated,amount,net):
    async with AsyncSession(classification_engine,expire_on_commit=False) as db:
        case=await seed(db,amount=amount,dated=dated,claim=True)
        before=deepcopy(case.date_request.payload) if dated else None
        with pytest.raises(ValueError,match='classification'):
            await calculate_payroll_statutory_result(db,company_id=case.company.id,payroll_calculation_id=case.calculations[0].id,actor_user_id=case.creator.id)
        request,review=await classify(db,case,dated=dated)
        result=await calculate_payroll_statutory_result(db,company_id=case.company.id,payroll_calculation_id=case.calculations[0].id,actor_user_id=case.creator.id)
        await db.commit()
        assert result.net_amount==D(net)
        lines=list((await db.scalars(select(TaxLine).where(TaxLine.payroll_statutory_result_id==result.id,TaxLine.component=='personal_income_tax'))).all())
        assert sum(row.benefit_amount_applied for row in lines)==D(8320)
        decision=await db.get(Decision,lines[0].source_psp_decision_id)
        income=next(row for row in decision.source_snapshot['incomes'] if row['payroll_calculation_line_id']==case.line.id)
        assert income['source_proof']['classification_proof']['review']['id']==review.id
        parts=[s['reviewed_income_parts'] for a in decision.decision['allocations'] for s in a['sources'] if s['payroll_calculation_line_id']==case.line.id]
        assert sum(D(p['source_amount']) for group in parts for p in group)==D(amount)
        assert (await request_income_classification(db,company_id=case.company.id,data=body(case,dated=dated),actor_id=case.creator.id)).id==request.id
        assert (await review_income_classification(db,company_id=case.company.id,request_id=request.id,actor_id=case.reviewer.id)).id==review.id
        if dated:assert case.date_request.payload==before


async def test_missing_dates_self_review_and_conflicting_dates_are_blocked(classification_engine):
    async with AsyncSession(classification_engine,expire_on_commit=False) as db:
        case=await seed(db,dated=False)
        with pytest.raises(ValueError,match='actual dated'):
            await request_income_classification(db,company_id=case.company.id,data=body(case),actor_id=case.creator.id)
        request=await request_income_classification(db,company_id=case.company.id,data=body(case,dated=False),actor_id=case.creator.id)
        with pytest.raises(ValueError,match='Independent'):
            await review_income_classification(db,company_id=case.company.id,request_id=request.id,actor_id=case.creator.id)
        with pytest.raises(DBAPIError):
            async with db.begin_nested():
                db.add(Review(company_id=case.company.id,request_id=request.id,line_id=case.line.id,
                    reviewed_by=case.creator.id,reviewed_fingerprint=request.fingerprint,reviewed_source_sha256=request.source_sha256))
                await db.flush()
        await review_income_classification(db,company_id=case.company.id,request_id=request.id,actor_id=case.reviewer.id)
        await db.commit()
        conflicting=await request_income_dates(db,company_id=case.company.id,actor_id=case.creator.id,data=IncomeDateRequestCreate(
            line_id=case.line.id,request_key='SYNTHETIC-CONFLICT',document_reference='SYNTHETIC contradictory date evidence',
            dates=[dict(income_date=date(2026,9,12),amount=-1000)]))
        with pytest.raises(DBAPIError):
            async with db.begin_nested():
                await approve_income_dates(db,company_id=case.company.id,request_id=conflicting.id,actor_id=case.reviewer.id)


async def test_direct_sql_source_tamper_and_history_mutation_are_rejected(classification_engine):
    async with AsyncSession(classification_engine,expire_on_commit=False) as db:
        case=await seed(db)
        request=await request_income_classification(db,company_id=case.company.id,data=body(case),actor_id=case.creator.id)
        tampered=deepcopy(request.source_snapshot);tampered['dates'][0]['amount']='-300'
        payload=body(case);payload.update(version='payroll-income-classification-v1',request_key='SYNTHETIC-TAMPER')
        with pytest.raises(DBAPIError):
            async with db.begin_nested():
                db.add(Request(company_id=case.company.id,employee_id=case.employee.id,payroll_period_id=request.payroll_period_id,
                    line_id=case.line.id,request_key=payload['request_key'],payload=payload,fingerprint=source_hash(payload),
                    source_snapshot=tampered,source_sha256=source_hash(tampered),created_by=case.creator.id))
                await db.flush()
        await review_income_classification(db,company_id=case.company.id,request_id=request.id,actor_id=case.reviewer.id)
        await db.commit()
        with pytest.raises(DBAPIError):
            async with db.begin_nested():
                await db.execute(update(Request).where(Request.id==request.id).values(source_sha256='0'*64))


async def test_sql_rejects_moving_signed_wage_between_reviewed_dates_even_with_same_total(classification_engine):
    import json
    async with AsyncSession(classification_engine,expire_on_commit=False) as db:
        case=await seed(db,dated=False,claim=True);await classify(db,case,dated=False)
        result=await calculate_payroll_statutory_result(db,company_id=case.company.id,payroll_calculation_id=case.calculations[0].id,actor_user_id=case.creator.id)
        await db.commit()
        decision=await db.scalar(select(Decision).where(Decision.company_id==case.company.id))
        body_json=deepcopy(decision.decision)
        source=next(s for a in body_json['allocations'] for s in a['sources'] if s['payroll_calculation_line_id']==case.line.id)
        source['reviewed_income_parts']=[dict(source_amount='-300',income_effective_from='2026-09-10',income_effective_to='2026-09-10'),
            dict(source_amount='-700',income_effective_from='2026-09-20',income_effective_to='2026-09-20')]
        with pytest.raises(DBAPIError,match='move approved wage amounts'):
            async with db.begin_nested():
                await db.execute(text("SELECT erp_psp_allocations_check(jsonb_populate_record(NULL::payroll_psp_monthly_decisions,to_jsonb(d)||jsonb_build_object('decision',CAST(:body AS jsonb)))) FROM payroll_psp_monthly_decisions d WHERE d.id=:id"),
                    dict(id=decision.id,body=json.dumps(body_json)))


async def test_paid_tax_correction_inherits_exact_review_without_rewriting_original_dates(classification_engine):
    async with AsyncSession(classification_engine,expire_on_commit=False) as db:
        case=await seed(db,dated=True);request,review=await classify(db,case)
        await financial_setup(db,case,paid=True)
        history=await _rows(db,case.company.id,(*HISTORY_MODELS,Decision,Binding,Request,Review))
        data=TaxPolicyCorrectionCreate(calculation_id=case.calculations[0].id,request_key='SYNTHETIC-CLASSIFIED-PAID-CORRECTION',
            reason='SYNTHETIC reviewed USC ceiling on unchanged classified manual income',correction_date=date(2026,10,28),
            evidence_reference='SYNTHETIC actual reviewed correction proof',evidence_date=date(2026,10,27),
            changes=dict(profiles=[],rules=[dict(component='unified_social_contribution',employment_kind='primary',base_mode='gross',
                maximum_base_amount=15000,rule_code='SYNTHETIC-CEILING',rule_version='1',effective_from=date(2026,9,1),effective_to=date(2026,9,30))]))
        tax_request=await request_tax_policy_correction(db,company_id=case.company.id,data=data,actor_id=case.creator.id)
        app=await apply_tax_policy_correction(db,company_id=case.company.id,request_id=tax_request.id,actor_id=case.reviewer.id)
        await db.commit()
        replacement=await db.scalar(select(Line).where(Line.payroll_calculation_id==app.payroll_calculation_ids[0],Line.line_type=='manual_adjustment'))
        days,proof=await approved_income_classification(db,company_id=case.company.id,line=replacement)
        assert proof['review']['id']==review.id and proof['lineage_ids']==[replacement.id,case.line.id]
        after=await _rows(db,case.company.id,(*HISTORY_MODELS,Decision,Binding,Request,Review))
        assert all(all(row in after[table] for row in rows) for table,rows in history.items())
        assert sum(days.values(),D(0))==-1000
        from app.services.payroll_sick_settlement_service import sick_settlement_summary
        settled=await sick_settlement_summary(db,company_id=case.company.id,calculation_id=app.payroll_calculation_ids[0],as_of=date(2026,10,28))
        assert settled['employee_settled']==D(16170) and settled['employee_due']==0

"""All 14 PSP categories: native documents, factual review and independent SQL.

Every document and identity is SYNTHETIC. This proves implementation parity,
not an external approval of the normative candidate or a real employee claim.
"""
import json
import os
from dataclasses import asdict
from decimal import Decimal as D
import pytest
from sqlalchemy import select, text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession
from test_employee_foundation import employee_engine
from test_payroll_tax_policy_corrections_postgresql import tax_engine
from test_payroll_psp_claims_postgresql import psp_engine, setup_case, doc, register_claim, approve, load, calculate, MONTH
from test_payroll_psp_resolver import SIMPLE
from app.models.payroll_psp import PayrollPSPClaimReview as Review
from app.services.payroll_psp_resolver import Category as C, DocumentKind as K
from app.services.payroll_psp_proof import canonical

pytestmark=[pytest.mark.asyncio,pytest.mark.skipif(os.getenv('RUN_POSTGRES_E2E')!='1',reason='Disposable PostgreSQL required')]
EXPECTED={C.BASE:1664,C.CHILDREN:3328,C.SINGLE_PARENT:4992,C.DISABLED_CHILD:2496,
    C.CHORNOBYL:2496,C.STUDENT:2496,C.DISABILITY:2496,C.HUMAN_RIGHTS:2496,C.COMBAT_ABROAD:2496,
    C.HIGHEST_AWARDS:3328,C.WWII_OR_DISABLED_COMBAT:3328,C.PERSECUTION:3328,C.FORCED_REMOVAL:3328,C.BLOCKADE:3328}


@pytest.mark.parametrize('category',list(C),ids=lambda value:value.value)
async def test_all_categories_have_native_sql_and_python_amount_parity(psp_engine,category):
    async with AsyncSession(psp_engine,expire_on_commit=False) as db:
        case=await setup_case(db);application=await doc(db,case)
        ground={'category':category.value};children=[]
        if category in SIMPLE:
            status,kinds=SIMPLE[category];ground['status']=status;ground['document_ids']=[]
            for kind in kinds:
                document=await doc(db,case,kind=kind.value);ground['document_ids'].append(document.id)
        if category in (C.CHILDREN,C.SINGLE_PARENT,C.DISABLED_CHILD):
            for key,disabled in [('child-a',False),('child-b',True)]:
                birth=await doc(db,case,kind=K.BIRTH_OR_PARENTAGE.value,subject=key)
                ids=[birth.id]
                if disabled:
                    medical=await doc(db,case,kind=K.CHILD_MEDICAL.value,subject=key);ids.append(medical.id)
                children.append(dict(key=key,born_on='2016-01-03',relationship='parent',
                    was_maintained_in_eligible_period=True,disabled_during_eligible_period=disabled,document_ids=ids))
        if category==C.SINGLE_PARENT:
            passport=await doc(db,case,kind=K.PASSPORT.value)
            ground.update(status='single_mother',not_in_registered_marriage=True,document_ids=[passport.id])
        request=await register_claim(db,case,application,grounds=[ground],children=children)
        await approve(db,case,request);await db.commit()
        verified=await load(db,case)
        for wage in ('0.00','100.00','4000.00','4660.00','4660.01'):
            result=calculate(case,verified,amount=wage)
            expected_applied = min(D(wage),D(EXPECTED[category])) if D(wage)<=4660 else D(0)
            assert result.applied==expected_applied
            if D(wage)<=4660:
                assert result.lawful_entitlement==D(EXPECTED[category])
            params=dict(co=case.company.id,emp=case.employee.id,month=MONTH,wage=D(wage),
                facts=json.dumps(request.payload['data']['facts']),
                pure=json.dumps(canonical(asdict(result))),ids=json.dumps(list(result.income_source_ids)))
            assert await db.scalar(text('''SELECT erp_psp_entitlement(:co,:emp,CAST(:facts AS jsonb),:month,:wage,CAST(:ids AS jsonb))
                = erp_psp_numeric_entitlement(CAST(:pure AS jsonb))'''),params), (category,wage)


async def test_sql_rejects_forged_document_ownership_even_with_recomputed_claim_hash(psp_engine):
    # Service subject validation is tested separately; this calls the actual
    # deployed factual checker directly to prove the database invariant too.
    from app.models.payroll_psp import PayrollPSPClaim as Claim
    from app.services.payroll_psp_proof import digest
    from copy import deepcopy
    async with AsyncSession(psp_engine,expire_on_commit=False) as db:
        case=await setup_case(db);application=await doc(db,case)
        request=await register_claim(db,case,application);await db.commit()
        snapshot={column.name:getattr(request,column.name) for column in Claim.__table__.columns}
        forged=deepcopy(snapshot['payload']);forged['data']['facts']['application_document_id']=2147483647
        snapshot['payload']=forged;snapshot['fingerprint']=digest(forged)
        with pytest.raises(DBAPIError):
            async with db.begin_nested():
                await db.execute(text('SELECT erp_psp_facts_check(jsonb_populate_record(NULL::payroll_psp_claims,CAST(:row AS jsonb)))'),
                    {'row':json.dumps(canonical(snapshot))})
        assert await db.scalar(select(Review.id).where(Review.company_id==case.company.id)) is None

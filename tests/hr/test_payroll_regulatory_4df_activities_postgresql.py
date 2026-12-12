"""Review supplementary 4DF sources against a real immutable payroll artifact."""
from datetime import date
import os
import xml.etree.ElementTree as ET

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from app.services.payroll_regulatory_4df_activities import review_retained_activities
from app.services.payroll_regulatory_artifact_service import read_regulatory_artifact
from app.services.payroll_regulatory_artifact_source import RegulatoryArtifactNotFound
from app.services.payroll_regulatory_form_fields import FormFieldError
from test_payroll_regulatory_artifact_postgresql import (
    employee_engine,tax_engine,psp_engine,artifact_engine,setup,persist,report,request,
    reverse_payroll_disbursement_journal,
)
from test_payroll_regulatory_4df_activities import evidence, facts, RECEIPT, digest

pytestmark = [pytest.mark.asyncio, pytest.mark.skipif(
    os.getenv('RUN_POSTGRES_E2E')!='1',reason='Disposable PostgreSQL required')]


async def test_separate_proof_projects_corrected_interest_without_rewriting_salary(artifact_engine):
    async with AsyncSession(artifact_engine,expire_on_commit=False) as db:
        c=await setup(db)
        company=c.company.id
        first=await persist(db,c)
        await db.commit()
        original=await read_regulatory_artifact(db,company_id=company,artifact_id=first['id'])
        retained=bytes(original.xml_bytes)
        old=evidence(facts(reference=first['artifact_sha256'],grant=False))
        params=dict(company_id=company,artifact_id=first['id'],current=old)
        preview=await review_retained_activities(db,**params)
        assert preview['validation']['structure_valid']
        document=ET.fromstring(preview['xml'])
        assert document.findtext('DECLARBODY/R0201G03A')=='40.00'
        assert document.findtext('DECLARBODY/R01G03A')==ET.fromstring(retained).findtext('DECLARBODY/R01G03A')
        with pytest.raises(RegulatoryArtifactNotFound):
            await review_retained_activities(db,**dict(params,company_id=company+999))
        with pytest.raises(FormFieldError):
            await review_retained_activities(db,**dict(params,current=evidence(facts())))
        grant=await review_retained_activities(db,**dict(params,current=evidence(facts(reference=first['artifact_sha256']))))
        assert grant['xml'] is None and grant['projection']['section_iii']
        assert 'NATIVE_GRANT_SECTION_I_IDENTITIES_TAXES_AND_PAYMENTS' in grant['unresolved_dependencies']
        for payment in c.payments:
            await reverse_payroll_disbursement_journal(db,company_id=company,payroll_disbursement_id=payment.id,
                reversal_date=date(2026,9,30),reversed_by=c.creator.id)
        await db.commit()
        second_report=await report(db,c)
        change=request(c,key='SYNTHETIC-activity-reversal',previous=first['id'],document_type='correction')
        second=await persist(db,c,data=change,report_id=second_report.id)
        await db.commit()
        replacement=evidence(facts(reference=second['artifact_sha256'],grant=False,amount='41.00'))
        scope=dict(company_id=company,artifact_id=second['id'],current=replacement,previous=old)
        with pytest.raises(FormFieldError,match='receipt'):
            await review_retained_activities(db,**scope)
        corrected=await review_retained_activities(db,**scope,receipt=RECEIPT,receipt_sha256=digest(RECEIPT))
        assert corrected['validation']['structure_valid']
        body=ET.fromstring(corrected['xml']).find('DECLARBODY')
        assert body.findtext('R0201G03A')=='41.00' and body.findtext('R0202G03A')=='40.00'
        assert corrected['projection']['official_generation']=='BLOCKED'
        await db.refresh(original)
        assert bytes(original.xml_bytes)==retained and original.xml_sha256==first['xml_sha256']

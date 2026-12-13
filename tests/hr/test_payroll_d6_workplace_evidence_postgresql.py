"""SYNTHETIC PostgreSQL evidence, independent correction and old hash replay."""
import os
from copy import deepcopy
from datetime import date
from types import SimpleNamespace

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from test_employee_foundation import employee_engine
from test_payroll_tax_policy_corrections_postgresql import tax_engine
from test_payroll_psp_claims_postgresql import psp_engine
from test_payroll_personnel_reporting_facts_postgresql import personnel_engine, create, review
from test_payroll_regulatory_readiness_postgresql import seed
from test_payroll_d6_evidence_postgresql import request, reviewer_id, approve
from test_payroll_d6_workplace_evidence import documents
from app.models.employee import Employee
from app.schemas.payroll_d6_evidence import D6EvidenceCreate
from app.services.payroll_d6_evidence_service import create_evidence
from app.services.payroll_regulatory_personnel_projection import (
    FormFieldError, digest, project_documented_personnel, verify_documented_personnel,
)

pytestmark = [pytest.mark.asyncio, pytest.mark.skipif(
    os.getenv('RUN_POSTGRES_E2E') != '1', reason='Disposable PostgreSQL required')]


@pytest.mark.parametrize('code', [1, 2, 3])
async def test_later_reviewed_order_and_season_preserve_old_d6_fingerprint(personnel_engine, code):
    async with AsyncSession(personnel_engine, expire_on_commit=False) as db:
        company, actor, contract, calc, *_ = await seed(db)
        employee = await db.get(Employee, contract.employee_id)
        employee.tax_number = '0012345678'
        reviewer = await reviewer_id(db, company, actor)
        c = SimpleNamespace(company=company, creator=actor, employee=employee, contract=contract,
                            reviewer=SimpleNamespace(id=reviewer))
        await db.flush()
        await review(db, c, await create(db, c))
        scope = dict(company_id=company.id, kind='d6', payroll_period_id=calc.payroll_period_id)
        old = request(contract, calc, 'SYNTHETIC-retained-before-workplace')
        old.intervals[0].basis_code_candidate = 'ЗПЗ013А1'
        record = await create_evidence(db, company_id=company.id, actor_id=actor.id, data=old)
        await approve(db, company, reviewer, record)
        await db.commit()
        original = deepcopy(record.payload)
        assert not set(original['intervals'][0]) & {'attestation', 'seasonal_production'}
        previous = await project_documented_personnel(db, **scope)
        before, = previous['rows']
        assert previous['form_code'] == 'J0510611' and previous['reporting_month'] == '2026-09'
        workplace_tags = ('T1RXXXXG14S', 'T1RXXXXG15D', 'T1RXXXXG16')
        assert set(workplace_tags).isdisjoint(before['physical_xml_candidates'])
        for tag in workplace_tags:
            forged = deepcopy(previous)
            forged['rows'][0]['physical_xml_candidates'][tag] = 'UNSUPPORTED'
            del forged['packet_sha256']
            forged['packet_sha256'] = digest(forged)
            with pytest.raises(FormFieldError, match='current native evidence'):
                await verify_documented_personnel(db, packet=forged, **scope)
        data = request(contract, calc, 'SYNTHETIC-documented-workplace', previous=record.id).model_dump(mode='json')
        data['intervals'][0].update(basis_code_candidate='ЗПЗ013А1', **documents(code))
        amendment = D6EvidenceCreate.model_validate(data)
        next_record = await create_evidence(db, company_id=company.id, actor_id=actor.id, data=amendment)
        await db.commit()
        assert previous == await project_documented_personnel(db, **scope)
        with pytest.raises(ValueError, match='Independent reviewer'):
            await approve(db, company, actor.id, next_record)
        await approve(db, company, reviewer, next_record)
        await db.commit()
        packet = await project_documented_personnel(db, **scope)
        row, = packet['rows']
        assert row['checks'] == 'FULL_ROW_CONTRACT_CHECKED'
        assert row['physical_xml_candidates']['T1RXXXXG14S'] == '00057/А'
        assert row['physical_xml_candidates']['T1RXXXXG15D'] == '31082026'
        assert row['physical_xml_candidates']['T1RXXXXG16'] == str(code)
        await db.refresh(next_record)
        assert packet['form_code'] == 'J0510611' and packet['reporting_month'] == '2026-09'
        assert row['source_proof']['evidence_id'] == next_record.id
        interval, = next_record.payload['intervals']
        order, season = interval['attestation'], interval['seasonal_production']
        for document in (order, season):
            assert document['valid_from'] <= interval['start_date'] <= interval['end_date'] <= document['valid_to']
        expected = {
            'T1RXXXXG14S': order['order_number'],
            'T1RXXXXG15D': date.fromisoformat(order['order_date']).strftime('%d%m%Y'),
            'T1RXXXXG16': str(season['code_candidate']),
        }
        for tag, value in expected.items():
            assert row['physical_xml_candidates'][tag] == value
            forged = deepcopy(packet)
            del forged['rows'][0]['physical_xml_candidates'][tag]
            del forged['packet_sha256']
            forged['packet_sha256'] = digest(forged)
            with pytest.raises(FormFieldError, match='current native evidence'):
                await verify_documented_personnel(db, packet=forged, **scope)
        refs = row['source_proof']['workplace_documents']
        for key, value in documents(code).items():
            assert refs[key] == dict(json_pointer='/intervals/0/' + key, sha256=digest(value))
        assert await verify_documented_personnel(db, packet=packet, **scope)
        with pytest.raises(FormFieldError, match='current native evidence'):
            await verify_documented_personnel(db, packet=previous, **scope)
        await db.refresh(record)
        assert original == record.payload and digest(original) == record.fingerprint
        assert (await create_evidence(db, company_id=company.id, actor_id=actor.id, data=old)).id == record.id
        assert not db.new and not db.dirty and packet['official_generation'] == 'BLOCKED'

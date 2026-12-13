"""Candidate code checks use real v11 drafts. No filing authority is created."""
from hashlib import sha256
import json
import os
from pathlib import Path
import shutil
import xml.etree.ElementTree as ET

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from app.services import payroll_regulatory_form_fields as fields
from app.services.payroll_regulatory_artifact_service import read_regulatory_artifact
from app.services.payroll_regulatory_draft_preview import draft_preview
from test_payroll_regulatory_conditional_draft_postgresql import still_draft
from test_payroll_regulatory_artifact_postgresql import (
    employee_engine, tax_engine, psp_engine, artifact_engine, setup, persist,
)
from test_payroll_regulatory_form_fields import row
from app.services.payroll_regulatory_report_service import create_payroll_regulatory_report

pytestmark = [pytest.mark.asyncio, pytest.mark.skipif(
    os.environ.get('RUN_POSTGRES_E2E') != '1', reason='Disposable PostgreSQL required')]


@pytest.mark.parametrize('kind,valid,invalid', [
    ('d1', {'insured_category': '1', 'income_month': 9}, {'insured_category': '999'}),
    ('d6', {'special_service_code': 'ЗПЗ013А1', 'end_day': 30}, {'special_service_code': 'ЗЧК056Д2'}),
])
async def test_september_draft_rejects_unlisted_or_expired_codes(artifact_engine, kind, valid, invalid):
    async with AsyncSession(artifact_engine, expire_on_commit=False) as db:
        case = await setup(db, paid=False)
        report = await create_payroll_regulatory_report(db, company_id=case.company.id,
            payroll_period_id=case.period.id, report_kind=kind, created_by=case.creator.id)
        await db.commit()
        data = dict(company_id=case.company.id, report_id=report.id, kind=kind, tax_office_code='2601',
            declaration=dict(filing_date='2026-10-15', director_identity='0012345678',
                             director_name='SYNTHETIC director'))
        current = dict(row(kind), **valid)
        preview = await draft_preview(db, rows=[current], **data)
        assert preview['official_generation'] == 'BLOCKED' and preview['structure_valid']
        for defect in [invalid, {'special_service_code': 'BADCODE1'} if kind == 'd6' else {'insured_category': '88'}]:
            with pytest.raises(fields.FormFieldError, match='Order 4'):
                await draft_preview(db, rows=[dict(current, **defect)], **data)
        await still_draft(db, report)


async def test_relief_pairs_in_4df_and_no_incompatible_replacement(artifact_engine, tmp_path, monkeypatch):
    folder = Path(__file__).resolve().parents[2] / 'docs/normative_evidence/2026_12_13_completion/order4_annexes'
    catalog = json.loads((fields.ROOT / 'order4_v11_codes.json').read_bytes())
    for name, digest in catalog['source_sha256'].items():
        assert sha256((folder / name).read_bytes()).hexdigest() == digest
    assert sha256((folder / 'rows.csv').read_bytes()).hexdigest() == catalog['reference_index_sha256']
    async with AsyncSession(artifact_engine, expire_on_commit=False) as db:
        case = await setup(db, paid=True)
        result = await persist(db, case)
        await db.commit()
        proof = await read_regulatory_artifact(db, company_id=case.company.id, artifact_id=result['id'])
        raw = proof.xml_bytes
        assert ET.fromstring(raw).findtext('DECLARBODY/T1RXXXXG05') == '101'
        values = dict(row('4df'), taxpayer_identity=case.employee.tax_number)

        def mapped(income, relief=None, **options):
            data = dict(values, income_code=income)
            if relief is not None:
                data['tax_relief_code'] = relief
            if 'marker' in options:
                data['correction_marker'] = options.pop('marker')
            return fields.map_review_row('4df', data, reporting_month='2026-09', **options)

        for code in ('01', '02', '03', '04'):
            checked = mapped('101', code)
            assert checked['xml_fields']['T1RXXXXG08'] == code
            assert not checked['statutory_mapping_approved']
        for grant in ('201', '202', '203'):
            assert 'T1RXXXXG08' not in mapped(grant)['xml_fields']
            for code in ('01', '02', '03', '04'):
                with pytest.raises(fields.FormFieldError, match='Incompatible'):
                    mapped(grant, code)
        for income, relief in [('101', '99'), ('166', None), ('184', None), ('999', None)]:
            with pytest.raises(fields.FormFieldError, match='Order 4'):
                mapped(income, relief, marker=0, report_type='correction')
        deletion = mapped('201', '02', marker=1, report_type='correction')
        assert 'ACCEPTED_ROW_FOR_EXCLUSION' in deletion['unresolved_dependencies']
        assert deletion['official_generation'] == 'BLOCKED'
        shutil.copytree(fields.ROOT, tmp_path/'codes')
        monkeypatch.setattr(fields, 'ROOT', tmp_path/'codes')
        (fields.ROOT/'order4_v11_codes.json').write_text('{}')
        with pytest.raises(fields.FormFieldError, match='fingerprint'):
            mapped('101', '01')
        await db.refresh(proof)
        assert proof.xml_bytes == raw
        await still_draft(db, case.report)

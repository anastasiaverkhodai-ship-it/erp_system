"""One real PostgreSQL setup, two distinct levels of coverage.

All 205 physical field definitions round-trip through PostgreSQL against four
actual draft reports. Only rendered 4DF cells have financial artifact coverage.
No candidate row, generated declaration, mapping decision or test table is inserted.
"""
from collections import Counter
from copy import deepcopy
from decimal import Decimal
from hashlib import sha256
import json
import os
from pathlib import Path
import xml.etree.ElementTree as ET

import pytest
from sqlalchemy import insert, select, text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from test_payroll_regulatory_artifact_postgresql import (
    employee_engine, tax_engine, psp_engine, artifact_engine, _install_guard_migration, setup, persist,
)
from app.models.payroll_regulatory_artifact import PayrollRegulatoryArtifact as Artifact
from app.models.payroll_regulatory_report import PayrollRegulatoryReport as Report, PayrollRegulatoryReportRow
from app.services.payroll_regulatory_artifact_service import read_regulatory_artifact
from app.services.payroll_regulatory_form_fields import field_contract
from app.services.payroll_regulatory_mapping_registry import APPROVED_MAPPINGS
from app.services.payroll_regulatory_report_service import create_payroll_regulatory_report
from app.services.payroll_regulatory_xsd_contract import form_structure, validate_electronic_structure
from app.services.payroll_tax_policy_correction_source import source_hash
from scripts.verify_phase13_review_bundle import CANDIDATES, FORM_COUNTS, Sources, verify_forms

pytestmark = [pytest.mark.asyncio, pytest.mark.skipif(
    os.environ.get('RUN_POSTGRES_E2E') != '1', reason='Disposable PostgreSQL copy required')]

# The actual candidate register is file-backed. Read it through JSONB values,
# never attach unapproved candidates to stored business rows. A different,
# genuine XML tag from the same form replaces exactly one catalog entry.
CATALOG = text("""
SELECT r.id AS draft_id, r.report_kind, candidate.ordinal, candidate.item,
       jsonb_set(candidate.item, '{xml_tag}', to_jsonb(candidate.alternate), false) AS changed,
       a.id AS artifact_id,
       CASE WHEN a.id IS NOT NULL THEN erp_regxml_cell(
                xmlparse(document convert_from(a.xml_bytes, 'UTF8')),
                'DECLARBODY', candidate.item->>'xml_tag',
                CASE WHEN candidate.item->>'section' = 'rows' THEN 1 ELSE NULL END)
       END AS physical_value
  FROM payroll_regulatory_reports r
  JOIN jsonb_to_recordset(CAST(:catalog AS jsonb))
       AS candidate(ordinal integer, item jsonb, alternate text)
       ON r.report_kind = candidate.item->>'form'
  LEFT JOIN payroll_regulatory_artifacts a
       ON a.company_id = r.company_id AND a.report_id = r.id
      AND a.payroll_period_id = r.payroll_period_id AND a.report_kind = r.report_kind
      AND a.status = 'internal_review_only'
 WHERE r.company_id = :company_id AND r.payroll_period_id = :period_id
   AND r.status = 'draft' AND r.generated_at IS NULL AND r.generated_by IS NULL
 ORDER BY candidate.ordinal
""")


def catalog(src):
    baseline = src.json(CANDIDATES + 'field_candidates.json')
    assert baseline['approved_mapping_count'] == 0 and baseline['official_generation'] == 'BLOCKED'
    contracts = {kind: field_contract(kind)['fields'] for kind in FORM_COUNTS}
    structures = {kind: form_structure(kind) for kind in FORM_COUNTS}
    records = []
    for ordinal, field in enumerate(baseline['fields']):
        kind = field['form']
        schema = structures[kind]
        assert schema['statutory_mapping_approved'] is False and schema['official_generation'] == 'BLOCKED'
        assert field['form_code'] == schema['form_code']
        assert field['physical_contract']['xsd']['sha256'] == schema['schema_sha256']
        assert field['approved_mapping'] is False and field['independent_review']['status'] == 'PENDING_APPROVAL'
        assert field['review_id'] == f"{kind}:{field['section']}:{field['xml_tag']}"
        keys = ('review_id', 'form', 'form_code', 'xml_tag', 'key', 'section', 'column',
                'label', 'rule', 'physical_contract', 'primary_form_cells')
        tags = [v['xml_tag'] for v in contracts[kind]]
        alternate = tags[(tags.index(field['xml_tag']) + 1) % len(tags)]
        records.append(dict(ordinal=ordinal, item={k: field[k] for k in keys}, alternate=alternate))
    return records


def verify_each_candidate(src, rows, expected):
    metadata = src.json(CANDIDATES + 'source_manifest.json')
    restored = [r['item'] for r in rows]
    assert len(restored) == len({row['review_id'] for row in restored}) == 205
    assert Counter(row['form'] for row in restored) == FORM_COUNTS
    assert restored == [item['item'] for item in expected]
    assert set(verify_forms(src, restored, metadata)) == set(FORM_COUNTS)
    checked = set()
    for ordinal, result in enumerate(rows):
        item, changed = result['item'], result['changed']
        assert result['ordinal'] == ordinal and result['report_kind'] == item['form']
        assert item != changed and changed == dict(item, xml_tag=expected[ordinal]['alternate'])
        single_change = restored.copy()
        single_change[ordinal] = changed
        with pytest.raises(ValueError, match='Physical XML fields changed'):
            verify_forms(src, single_change, metadata)
        checked.add(item['review_id'])
    assert len(checked) == 205


def mutated_artifacts(snapshot):
    """Change one actual value or document-type marker, then recompute both seals."""
    detail = ('T1RXXXXG03A', 'T1RXXXXG03', 'T1RXXXXG04A', 'T1RXXXXG04', 'T1RXXXXG5A', 'T1RXXXXG5')
    totals = ('R01G03A', 'R01G03', 'R01G04A', 'R01G04', 'R01G5A', 'R01G5')
    for key in ('HZY', 'HZM', 'HZN', 'HZU', *detail, *totals):
        row = deepcopy(snapshot)
        xml = ET.fromstring(row['xml_bytes'])
        body = xml.find('DECLARBODY')
        if key in detail or key in totals:
            element = body.find(key)
            assert element is not None
            if key in detail:
                assert element.attrib['ROWNUM'] == '1'
            element.text = format(Decimal(element.text) + Decimal('0.01'), '.2f')
            error = 'XML physical row' if key in detail else 'XML physical total'
        else:
            if key in ('HZN', 'HZU'):
                body.find('HZ').tag = key
            else:
                body.find(key).text = '2025' if key == 'HZY' else '8'
            error = 'Internal XML physical reporting month or document type mismatch'
        raw = ET.tostring(xml, encoding='utf-8', xml_declaration=True)
        assert raw != snapshot['xml_bytes']
        assert validate_electronic_structure('4df', raw)['structure_valid'] is True
        row['xml_bytes'] = raw
        row['xml_sha256'] = row['manifest']['xml_sha256'] = sha256(raw).hexdigest()
        row['manifest']['render']['document_sha256'] = row['xml_sha256']
        row['artifact_sha256'] = source_hash(row['manifest'])
        yield key, error, row


async def test_all_physical_identifiers_and_rendered_4df_financial_cells(artifact_engine):
    src = Sources(Path(__file__).resolve().parents[2])
    expected = catalog(src)
    assert APPROVED_MAPPINGS == ()
    async with AsyncSession(artifact_engine, expire_on_commit=False) as db:
        assert (await db.scalar(text('SELECT current_database()'))).startswith('erp_r3_copy_')
    await _install_guard_migration(artifact_engine, 'p13xmlmeta261212_internal_xml_metadata.py')
    async with AsyncSession(artifact_engine, expire_on_commit=False) as db:
        case = await setup(db, paid=True)
        company_id, period_id = case.company.id, case.period.id
        drafts = {'4df': case.report.id}
        for kind in ('d1', 'd5', 'd6'):
            report = await create_payroll_regulatory_report(db, company_id=company_id,
                payroll_period_id=period_id, report_kind=kind, created_by=case.creator.id)
            drafts[kind] = report.id
        await db.commit()
        # Get a genuine service-rendered, DB-validated internal document, then
        # rewind its insertion only. No official report status is changed.
        async with db.begin_nested() as trial:
            initial = await persist(db, case)
            cols = [c for c in Artifact.__table__.columns if c.name not in {'id', 'created_at'}]
            source = dict((await db.execute(select(*cols).where(Artifact.id == initial['id']))).mappings().one())
            await trial.rollback()
        failed_cells = set()
        for key, error, bad in mutated_artifacts(source):
            with pytest.raises(DBAPIError, match=error):
                async with db.begin_nested():
                    await db.execute(insert(Artifact.__table__).values(**bad))
            failed_cells.add(key)
        assert len(failed_cells) == 16
        assert await db.scalar(select(Artifact.id).where(Artifact.company_id == company_id)) is None
        saved = await persist(db, case)
        assert saved['official_generation'] == 'BLOCKED' and saved['statutory_mapping_approved'] is False
        await db.commit()

    async with AsyncSession(artifact_engine) as db:
        retained = await read_regulatory_artifact(db, company_id=company_id, artifact_id=saved['id'])
        assert bytes(retained.xml_bytes) == bytes(source['xml_bytes'])
        rows = (await db.execute(CATALOG, dict(company_id=company_id, period_id=period_id,
            catalog=json.dumps(expected, ensure_ascii=False)))).mappings().all()
        verify_each_candidate(src, rows, expected)
        body = ET.fromstring(retained.xml_bytes).find('DECLARBODY')
        rendered = set()
        for result in rows:
            item = result['item']
            assert result['draft_id'] == drafts[item['form']]
            if item['form'] != '4df':
                assert result['artifact_id'] is None and result['physical_value'] is None
                continue
            assert result['artifact_id'] == saved['id']
            cell = body.find(item['xml_tag'])
            assert result['physical_value'] == (cell.text if cell is not None else '')
            if cell is not None:
                assert item['section'] not in {'section_ii', 'section_iii'}
                rendered.add(item['xml_tag'])
        assert rendered == {cell.tag for cell in body}
        assert failed_cells - {'HZN', 'HZU'} <= rendered
        assert body.findtext('HZ') == '1' and body.findtext('R01G03') == '4000.00'
        assert (await db.scalars(select(Report.status).where(Report.company_id == company_id,
            Report.payroll_period_id == period_id))).all() == ['draft'] * 4
        assert await db.scalar(select(PayrollRegulatoryReportRow.id)
                              .where(PayrollRegulatoryReportRow.company_id == company_id)) is None
        assert APPROVED_MAPPINGS == ()

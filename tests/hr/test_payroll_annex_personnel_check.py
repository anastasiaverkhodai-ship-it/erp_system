"""Only supported, independently projected original row cells may count."""
from unittest.mock import AsyncMock
from types import SimpleNamespace
import xml.etree.ElementTree as ET

import pytest

from app.services import payroll_annex_personnel_check as check
from app.services.payroll_regulatory_d5_d6_workflow import digest
from app.services.payroll_regulatory_form_fields import map_review_row
from tests.hr.test_payroll_regulatory_form_document import build
from tests.hr.test_payroll_regulatory_form_fields import row


def original(kind):
    source = row(kind)
    rows = [source, dict(source, insured_identity='0012345679')]
    xml = build(kind, rows=rows)['xml']
    native = [dict(physical_xml_candidates=map_review_row(
        kind, values, reporting_month='2026-10')['xml_fields']) for values in rows]
    return xml, native


@pytest.mark.parametrize('kind', ['d1','d5','d6'])
def test_subset_of_native_fields_excludes_declared_only_cells(kind):
    xml, native = original(kind)
    total = sum(len(r['physical_xml_candidates']) for r in native)
    name = next(f['xml_tag'] for f in check.field_contract(kind)['fields'] if f['key'] == 'first_name')
    del native[1]['physical_xml_candidates'][name]
    assert check._compare_rows(kind, xml, 2, native) == dict(
        rows_compared=2, matched_candidate_cells=total-1, unverified_declared_cells=1)


@pytest.mark.parametrize('kind', ['d1','d5','d6'])
@pytest.mark.parametrize('defect', ['order','missing','duplicate','wrong-position','ambiguous','changed','count'])
def test_scope_and_unambiguous_membership(kind, defect):
    xml, native = original(kind)
    root = ET.fromstring(xml)
    body = root.find('DECLARBODY')
    tag = next(f['xml_tag'] for f in check.field_contract(kind)['fields'] if f['key'] == 'insured_identity')
    first, second = body.findall(tag)
    if defect == 'order':
        native.reverse()
    if defect == 'missing':
        body.remove(first)
    if defect == 'duplicate':
        body.append(second)
    if defect == 'wrong-position':
        first.set('ROWNUM','0')
    if defect == 'ambiguous':
        first.text = second.text
        native[0]['physical_xml_candidates'] = {tag: second.text}
    if defect == 'changed':
        first.text = '0000000000'
    with pytest.raises(check.AnnexPersonnelError):
        check._compare_rows(kind, ET.tostring(root), 3 if defect == 'count' else 2, native)


@pytest.mark.parametrize('change', ['company_id','report_id','payroll_period_id','kind','revision','month','digest'])
def test_resealed_sibling_evidence_must_match_archive_scope(change):
    scope = dict(company_id=8, period_id=9, report_id=10, revision=3, kind='d1', reporting_month='2026-10')
    fields = dict(field_contract_sha256='0'*64, schema_sha256='1'*64, common_types_sha256='2'*64)
    packet = dict(fields, preview=dict(draft_scope=scope, form_code='J0510111'))
    source = dict(fields, schema='payroll-personnel-physical-candidates-v1', kind='d1', company_id=8,
                  reporting_month='2026-09' if change=='month' else '2026-10', payroll_period_id=9,
                  form_code='J0510111', review_only=True, statutory_mapping_approved=False,
                  official_generation='BLOCKED', status='INTERNAL_CANDIDATES', rows=[{}])
    source['packet_sha256'] = 'f'*64 if change=='digest' else digest(source)
    witness = dict(schema='payroll-personnel-source-comparison-v1', company_id=8, payroll_period_id=9,
                   report_id=10, report_revision=3, kind='d1', review_only=True, official_generation='BLOCKED',
                   statutory_mapping_approved=False, historical_personnel_projection_verified=False,
                   current_personnel_packets=[source])
    if change not in ('month','digest'):
        witness['report_revision' if change=='revision' else change] = 100
    witness['comparison_sha256'] = digest(witness)
    with pytest.raises(check.AnnexPersonnelError):
        check._personnel_rows(packet, witness, 10)


@pytest.mark.asyncio
@pytest.mark.parametrize('mode', ['new','correction'])
async def test_replacements_do_not_compare_as_complete_originals(monkeypatch, mode):
    db = SimpleNamespace(new=[], dirty=[], deleted=[])
    saved = SimpleNamespace(id=1, company_id=8, report_id=10, archive_sha256='a'*64)
    monkeypatch.setattr(check, 'load_verified', AsyncMock(return_value=(saved, {'document_type':mode}, b'')))
    compare = AsyncMock()
    monkeypatch.setattr(check,'reconcile_saved_personnel',compare)
    with pytest.raises(check.AnnexPersonnelError):
        await check.compare_personnel(db, company_id=8, archive_id=1, personnel_report_id=11,
                                      trusted_sha256=saved.archive_sha256)
    compare.assert_not_called()

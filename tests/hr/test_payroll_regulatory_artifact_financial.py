"""Retained section I integrity without a live company, filing authority or DB."""
from copy import deepcopy
from hashlib import sha256
from unittest.mock import AsyncMock
import xml.etree.ElementTree as ET

import pytest

from app.services import payroll_regulatory_artifact_service as service
from app.services.payroll_regulatory_artifact_source import RegulatoryArtifactError
from app.services.payroll_regulatory_4df_native_projection import (
    project_4df_replacement, project_native_4df,
)
from app.services.payroll_tax_policy_correction_source import source_hash
from test_payroll_regulatory_artifact import retained
from test_payroll_regulatory_native_psp_4df import inputs, preview


def seal(packet):
    packet['packet_sha256'] = source_hash({k: v for k, v in packet.items() if k != 'packet_sha256'})


def refresh(row, raw=None):
    if raw is not None:
        row.xml_bytes = raw
    row.xml_sha256 = row.manifest['render']['document_sha256'] = sha256(row.xml_bytes).hexdigest()
    row.source_sha256 = source_hash(row.source_snapshot)
    row.request_sha256 = source_hash(row.request)
    for key in ('request_sha256', 'source_sha256', 'xml_sha256', 'version', 'report_id',
                'document_type', 'previous_artifact_id', 'previous_sha256'):
        row.manifest[key] = getattr(row, key)
    row.artifact_sha256 = source_hash(row.manifest)
    return row


def with_packet(row, packet):
    render = preview(packet)
    raw = render.pop('xml')
    row.manifest.update(render=render, emitted_packet=deepcopy(packet))
    return refresh(row, raw)


@pytest.fixture(scope='module')
def original():
    row = retained()
    packet = row.source_snapshot['original_packet']
    packet['rows'][0]['values'].update(hire_date='2026-09-01', termination_date='2026-09-30')
    seal(packet)
    return with_packet(row, packet)


def replacement(previous, kind):
    row = deepcopy(previous)
    row.id, row.version, row.report_id = 10, 2, 5
    row.previous_artifact_id, row.previous_sha256 = previous.id, previous.artifact_sha256
    row.request_key, row.document_type = 'SYNTHETIC-REPLACEMENT', kind
    row.request.update(report_id=row.report_id, previous_artifact_id=previous.id,
                       request_key=row.request_key, document_type=kind)
    data = inputs((), pit='720.00')
    data['gross_payment_candidates'][2]['gross_paid'] = '0.00'
    original = row.source_snapshot['original_packet'] = project_native_4df(**data)
    packet = project_4df_replacement(previous.source_snapshot['original_packet'], original, report_type=kind)
    return with_packet(row, packet)


@pytest.fixture(scope='module')
def correction(original):
    return replacement(original, 'correction')


def test_valid_retained_rows_include_dates_and_an_extra_blank_relief_row(original):
    assert service.verify_retained_artifact(original) is original
    body = ET.fromstring(original.xml_bytes).find('DECLARBODY')
    assert body.findtext('T1RXXXXG06D') == '01092026'
    assert body.findtext('T1RXXXXG07D') == '30092026'
    assert [cell.text for cell in body.findall('T1RXXXXG08')] == ['02', '04']
    assert [cell.get('ROWNUM') for cell in body.findall('T1RXXXXG03A')] == ['1']


@pytest.mark.parametrize('suffix', [
    '02', '03A', '03', '04A', '04', '5A', '5', '05', '06D', '07D', '08', '09',
    'R01G03A', 'R01G03', 'R01G04A', 'R01G04', 'R01G5A', 'R01G5',
])
def test_each_rehashed_physical_cell_must_match_the_packet(correction, suffix):
    row = deepcopy(correction)
    doc = ET.fromstring(row.xml_bytes)
    tag = suffix if suffix.startswith('R01') else 'T1RXXXXG' + suffix
    cell = doc.find('DECLARBODY/' + tag)
    assert cell is not None
    cell.text = '0' if suffix == '09' else '999.99'
    with pytest.raises(RegulatoryArtifactError):
        service.verify_retained_artifact(refresh(row, ET.tostring(doc, encoding='utf-8')))


@pytest.mark.parametrize('case', [
    'missing', 'duplicate', 'extra', 'wrong_section', 'zero', 'negative', 'leading_zero',
    'unknown_row', 'unindexed', 'another_attribute', 'nested', 'namespace', 'unknown_tag',
    'indexed_total', 'missing_total', 'duplicate_total', 'swapped_row', 'blank_extra_amount',
])
def test_rehashed_physical_membership(correction, case):
    row = deepcopy(correction)
    root = ET.fromstring(row.xml_bytes)
    head, body = root
    first = body.find('T1RXXXXG03')
    total = body.find('R01G03')
    if case == 'missing':
        body.remove(first)
    elif case == 'duplicate':
        body.append(deepcopy(first))
    elif case == 'extra':
        ET.SubElement(body, first.tag, ROWNUM='2').text = '0.00'
    elif case == 'blank_extra_amount':
        ET.SubElement(body, first.tag, ROWNUM='2')
    elif case == 'wrong_section':
        extra = deepcopy(first)
        extra.attrib.clear()
        head.append(extra)
    elif case in ('zero', 'negative', 'leading_zero', 'unknown_row'):
        first.set('ROWNUM', {'zero':'0', 'negative':'-1', 'leading_zero':'01', 'unknown_row':'4'}[case])
    elif case == 'unindexed':
        first.attrib.clear()
    elif case == 'another_attribute':
        first.set('other', '1')
    elif case == 'nested':
        ET.SubElement(first, 'X')
    elif case == 'namespace':
        ET.SubElement(body, '{urn:fake}' + first.tag, ROWNUM='1').text = first.text
    elif case == 'unknown_tag':
        ET.SubElement(body, 'T1RXXXXG99', ROWNUM='1').text = '0.00'
    elif case == 'indexed_total':
        total.set('ROWNUM', '1')
    elif case == 'missing_total':
        body.remove(total)
    elif case == 'duplicate_total':
        body.append(deepcopy(total))
    else:
        first.set('ROWNUM', '3')
        body.findall(first.tag)[1].set('ROWNUM', '1')
    with pytest.raises(RegulatoryArtifactError):
        service.verify_retained_artifact(refresh(row, ET.tostring(root, encoding='utf-8')))


@pytest.mark.parametrize('case', [
    'physical', 'signed', 'projection', 'count', 'status', 'approval', 'stale_packet',
    'original_totals', 'signed_totals', 'previous_digest', 'replacement_digest', 'link',
    'wrong_basis', 'missing_fields', 'forged_source_row', 'extra_code_owner', 'boolean_marker',
])
def test_resealed_correction_requires_retained_values_and_hashes(correction, case):
    row = deepcopy(correction)
    render, packet = row.manifest['render'], row.manifest['emitted_packet']
    original = row.source_snapshot['original_packet']
    if case == 'physical':
        render['physical_row_totals']['gross_accrued'] = '0.00'
    elif case == 'signed':
        render['signed_reconciliation']['gross_paid'] = '4000.00'
    elif case == 'projection':
        render['projection_sha256'] = '0'*64
    elif case == 'count':
        render['row_count'] = 2
    elif case == 'status':
        render['official_generation'] = 'READY'
    elif case == 'approval':
        render['statutory_mapping_approved'] = True
    elif case == 'stale_packet':
        packet['rows'][0]['values']['gross_paid'] = '1.00'
    elif case == 'original_totals':
        original['source_totals']['gross_paid'] = '4000.00'
    elif case == 'signed_totals':
        packet['source_totals']['gross_paid'] = render['signed_reconciliation']['gross_paid'] = '4000.00'
    elif case == 'previous_digest':
        packet['previous_packet_sha256'] = '0'*64
    elif case == 'replacement_digest':
        packet['replacement_packet_sha256'] = '0'*64
    elif case == 'link':
        packet['rows'][0]['provenance']['retained_packet_sha256'] = '0'*64
    elif case == 'wrong_basis':
        packet['source_totals_basis'] = 'XML_TOTALS'
    elif case == 'missing_fields':
        packet['missing_fields'] = ['gross_paid']
    elif case == 'forged_source_row':
        original['rows'][0]['provenance']['decision_id'] = 99999
    elif case == 'extra_code_owner':
        packet['rows'][1]['provenance']['decision_id'] = 99999
    else:
        packet['rows'][0]['values']['correction_marker'] = True
    if case in ('original_totals', 'forged_source_row'):
        seal(original)
        packet['replacement_packet_sha256'] = original['packet_sha256']
        packet['rows'][2]['provenance']['retained_packet_sha256'] = original['packet_sha256']
    if case not in ('projection', 'stale_packet'):
        seal(packet)
        render['projection_sha256'] = packet['packet_sha256']
    with pytest.raises(RegulatoryArtifactError):
        service.verify_retained_artifact(refresh(row))


@pytest.mark.asyncio
@pytest.mark.parametrize('kind', ['new', 'correction'])
async def test_chain_uses_only_retained_bytes_and_both_originals(monkeypatch, original, kind):
    row = replacement(original, kind)
    before = deepcopy(row)
    def unexpected(*args, **kwargs):
        pytest.fail('A retained read cannot recapture or regenerate')
    monkeypatch.setattr(service, 'capture_regulatory_artifact_source', unexpected)
    monkeypatch.setattr(service, 'build_native_4df_preview', unexpected)
    db = AsyncMock()
    db.scalar.side_effect = [row, original]
    assert await service.read_regulatory_artifact(db, company_id=1, artifact_id=row.id) is row
    assert row == before and db.scalar.await_count == 2
    render = row.manifest['render']
    assert render['physical_row_totals']['gross_paid'] == '4000.00'
    assert render['signed_reconciliation']['gross_paid'] == '-4000.00'
    assert render['physical_row_totals']['gross_accrued'] == '8000.00'
    assert render['signed_reconciliation']['gross_accrued'] == '0.00'
    assert service.artifact_response(row)['official_generation'] == 'BLOCKED'


@pytest.mark.asyncio
async def test_chain_rejects_rehashed_exclusion_from_an_unrelated_original(original, correction):
    row = deepcopy(correction)
    packet = row.manifest['emitted_packet']
    packet['previous_packet_sha256'] = 'e'*64
    for item in packet['rows'][:2]:
        item['provenance']['retained_packet_sha256'] = 'e'*64
    seal(packet)
    row.manifest['render']['projection_sha256'] = packet['packet_sha256']
    db = AsyncMock()
    db.scalar.side_effect = [refresh(row), original]
    with pytest.raises(RegulatoryArtifactError):
        await service.read_regulatory_artifact(db, company_id=1, artifact_id=row.id)
    assert db.scalar.await_count == 2

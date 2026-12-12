"""Rehashed bytes must retain their truthful period and document type."""
from copy import deepcopy
from hashlib import sha256
import xml.etree.ElementTree as ET

import pytest

from app.services.payroll_regulatory_artifact_service import verify_retained_artifact
from app.services.payroll_regulatory_artifact_source import RegulatoryArtifactError
from app.services.payroll_tax_policy_correction_source import source_hash
from test_payroll_regulatory_artifact import retained


def reseal(row, raw):
    row.xml_bytes = raw
    row.xml_sha256 = sha256(raw).hexdigest()
    row.manifest['xml_sha256'] = row.manifest['render']['document_sha256'] = row.xml_sha256
    row.artifact_sha256 = source_hash(row.manifest)
    return row


def test_original_retained_body_agrees_with_its_source_and_header():
    row = retained()
    assert verify_retained_artifact(row) is row
    root = ET.fromstring(row.xml_bytes)
    assert root.findtext('DECLARBODY/HZY') == root.findtext('DECLARHEAD/PERIOD_YEAR') == '2026'
    assert root.findtext('DECLARBODY/HZM') == root.findtext('DECLARHEAD/PERIOD_MONTH') == '9'
    assert root.findtext('DECLARBODY/HZ') == '1'


@pytest.mark.parametrize('variant', [
    'year', 'month', 'both_headers', 'new', 'correction', 'zero', 'extra', 'duplicate',
    'attributes', 'nested', 'namespace', 'missing', 'wrong_section', 'duplicate_body',
    'transport_only', 'period_type', 'bad_subtype', 'malformed', 'doctype', 'request', 'source',
])
def test_rehashed_metadata_does_not_change_reporting_identity(variant):
    row = retained()
    root = ET.fromstring(row.xml_bytes)
    head, body = root
    if variant == 'year':
        body.find('HZY').text = '2025'
    elif variant in {'month', 'both_headers'}:
        body.find('HZM').text = '8'
        if variant == 'both_headers':
            head.find('PERIOD_MONTH').text = '8'
    elif variant in {'new', 'correction'}:
        body.find('HZ').tag = 'HZN' if variant == 'new' else 'HZU'
    elif variant == 'zero':
        body.find('HZ').text = '0'
    elif variant in {'extra', 'duplicate'}:
        ET.SubElement(body, 'HZU' if variant == 'extra' else 'HZ').text = '1'
    elif variant == 'attributes':
        body.find('HZY').set('ROWNUM', '1')
    elif variant == 'nested':
        ET.SubElement(body.find('HZY'), 'OTHER')
    elif variant == 'namespace':
        ET.SubElement(body, '{urn:example}HZN').text = '1'
    elif variant == 'missing':
        body.remove(body.find('HZM'))
    elif variant == 'wrong_section':
        ET.SubElement(head, 'HZY').text = '2026'
    elif variant == 'duplicate_body':
        root.append(deepcopy(body))
    elif variant == 'transport_only':
        head.find('C_DOC_STAN').text = '2'
    elif variant == 'period_type':
        head.find('PERIOD_TYPE').text = '2'
    elif variant == 'bad_subtype':
        head.find('C_DOC_SUB').text = '101'
    elif variant == 'request':
        row.request['document_type'] = 'correction'
        row.manifest['request_sha256'] = row.request_sha256 = source_hash(row.request)
    elif variant == 'source':
        row.source_snapshot['reporting_month'] = '2026-08'
        row.manifest['source_sha256'] = row.source_sha256 = source_hash(row.source_snapshot)
    raw = ET.tostring(root, encoding='utf-8')
    if variant == 'malformed':
        raw = raw[:-4]
    elif variant == 'doctype':
        raw = b'<!DOCTYPE DECLAR>' + raw
    with pytest.raises(RegulatoryArtifactError, match='reporting month'):
        verify_retained_artifact(reseal(row, raw))

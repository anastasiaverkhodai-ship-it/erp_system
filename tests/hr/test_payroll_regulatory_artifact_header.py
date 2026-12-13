"""Synthetic historical 4DF v1 headers, independent of present company data."""
from copy import deepcopy
import xml.etree.ElementTree as ET

import pytest

from app.services.payroll_regulatory_artifact_header import verify_retained_header
from app.services.payroll_regulatory_artifact_source import RegulatoryArtifactError
from app.services.payroll_tax_policy_correction_source import source_hash
from test_payroll_regulatory_artifact import retained
from test_payroll_regulatory_xml_period import reseal


def checked(row, root):
    row.manifest['request_sha256'] = row.request_sha256 = source_hash(row.request)
    row.manifest['source_sha256'] = row.source_sha256 = source_hash(row.source_snapshot)
    reseal(row, ET.tostring(root, encoding='utf-8'))
    verify_retained_header(row, ET.fromstring(row.xml_bytes))


@pytest.mark.parametrize('accountant', [False, True])
def test_header_preserves_distinct_report_and_document_numbers_and_employee_scope(accountant):
    row = retained()
    source = row.source_snapshot
    root = ET.fromstring(row.xml_bytes)
    head, body = root
    row.request['document_number'] = 27
    head.find('C_DOC_CNT').text = '27'
    if accountant:
        for key, tag, value in [('accountant_identity', 'HKBUH', '0123456789'),
                                ('accountant_name', 'HBUH', 'SYNTHETIC accountant')]:
            row.request['header'][key] = source['header'][key] = value
            source['header_provenance'][key] = deepcopy(source['header_provenance']['director_name'])
            ET.SubElement(body, tag).text = value
    before = deepcopy(source)
    checked(row, root)
    assert source == before
    assert len(source['original_packet']['rows']) == 2 and body.findtext('R00G01I') == '1'
    assert body.findtext('HNUM') == '1' and head.findtext('C_DOC_CNT') == '27'


@pytest.mark.parametrize('tag,value', [
    ('TIN', '87654321'), ('C_DOC_TYPE', '1'), ('C_DOC_CNT', '2'), ('C_REG', '27'), ('C_RAJ', '2'),
    ('C_STI_ORIG', '2602'), ('D_FILL', '20102026'), ('HFILL', '20102026'), ('HNUM', '2'),
    ('HNAME', 'SYNTHETIC other'), ('HTIN', '87654321'), ('HKATOTTG', 'UA80000000000093318'),
    ('R00G01I', '2'), ('R00G02I', '1'), ('HKBOS', '0123456789'), ('HBOS', 'SYNTHETIC another'),
])
def test_rehashed_scalar_must_still_match_declaration_and_sources(tag, value):
    row = retained()
    root = ET.fromstring(row.xml_bytes)
    cell = root.find('./*/' + tag)
    assert cell.text != value
    cell.text = value
    with pytest.raises(RegulatoryArtifactError, match='Retained XML header'):
        checked(row, root)


@pytest.mark.parametrize('case', ['duplicate', 'missing', 'wrong_section', 'nested', 'attribute', 'namespace',
                                  'accountant', 'unexpected_transport'])
def test_exact_scalar_membership(case):
    row = retained()
    root = ET.fromstring(row.xml_bytes)
    head, body = root
    cell = body.find('HNAME')
    if case == 'duplicate':
        body.append(deepcopy(cell))
    elif case == 'missing':
        body.remove(cell)
    elif case == 'wrong_section':
        body.remove(cell)
        head.append(cell)
    elif case == 'nested':
        ET.SubElement(cell, 'TEXT')
    elif case == 'attribute':
        cell.set('ROWNUM', '1')
    elif case == 'namespace':
        ET.SubElement(body, '{urn:example}HNAME').text = cell.text
    elif case == 'accountant':
        ET.SubElement(body, 'HBUH').text = 'SYNTHETIC accountant'
    else:
        ET.SubElement(head, 'SOFTWARE').text = 'unsupported'
    with pytest.raises(RegulatoryArtifactError, match='Retained XML header'):
        checked(row, root)


@pytest.mark.parametrize('case', [
    'company_id', 'source_company', 'request_director', 'joint_director', 'joint_company', 'authority',
    'authority_reference', 'report', 'key', 'request_review', 'review_employee', 'review_tax_number',
    'review_validity', 'self_review', 'employee_scope', 'headcount', 'civil_scope', 'period_end', 'provenance',
])
def test_rehashed_snapshots_and_request_must_agree_even_if_xml_matches_one_side(case):
    row = retained()
    root = ET.fromstring(row.xml_bytes)
    source = row.source_snapshot
    review = source['identity_reviews'][0]
    if case == 'company_id':
        source['company']['id'] = 8
    elif case == 'source_company':
        source['company']['edrpou'] = '87654321'
    elif case == 'request_director':
        row.request['header']['director_name'] = 'SYNTHETIC other'
    elif case == 'joint_director':
        source['header']['director_name'] = root.find('DECLARBODY/HBOS').text = 'SYNTHETIC other'
    elif case == 'joint_company':
        source['header']['company_name'] = root.find('DECLARBODY/HNAME').text = 'SYNTHETIC other'
    elif case == 'authority':
        source['header_provenance']['director_identity']['status'] = 'APPROVED'
    elif case == 'authority_reference':
        row.request['header']['source_reference'] = 'SYNTHETIC other'
    elif case == 'report':
        row.request['report_id'] += 1
    elif case == 'key':
        row.request['request_key'] += '-2'
    elif case == 'request_review':
        row.request['identity_review_ids']['2'] += 1
    elif case == 'review_employee':
        review['employee_id'] = 8
    elif case == 'review_tax_number':
        review['tax_number'] = '0123456789'
    elif case == 'review_validity':
        review['valid_to'] = '2026-09-29'
    elif case == 'self_review':
        review['reviewed_by'] = review['created_by']
    elif case == 'employee_scope':
        source['employee_ids'].append(2)
    elif case == 'headcount':
        source['header']['employment_count'] = 2
        root.find('DECLARBODY/R00G01I').text = '2'
    elif case == 'civil_scope':
        source['header']['civil_contract_count'] = False
    elif case == 'period_end':
        source['period']['end_date'] = '2026-09-29'
    else:
        source['header_provenance']['employment_count']['employee_ids'] = [8]
    with pytest.raises(RegulatoryArtifactError, match='Retained XML header'):
        checked(row, root)

"""Render source-linked 4DF candidate XML; official filing remains blocked."""
from collections import defaultdict
from datetime import date
from decimal import Decimal as D
from hashlib import sha256
import re
import xml.etree.ElementTree as ET
from app.services.payroll_regulatory_form_document import _elements, _header
from app.services.payroll_regulatory_form_fields import FormFieldError, _integer, field_contract, map_review_row
from app.services.payroll_regulatory_xsd_contract import form_structure, validate_electronic_structure
from app.services.payroll_regulatory_4df_native_projection import MONEY_FIELDS, verify_packet


def build_native_4df_preview(packet, *, header, tax_office_code, document_number=1):
    """Compose deterministic physical rows, preserving blank extra-code amounts.

    This is deliberately separate from the existing approved-mapping/finalizer
    path. Cryptographic fingerprints establish integrity, not legal approval.
    No output is persisted and no database operations occur here.
    """
    source = verify_packet(packet)
    if source['missing_fields']:
        raise FormFieldError('Cannot render missing gross-income payment as zero')
    if not source['rows'] or len(source['rows']) > 10000:
        raise FormFieldError('One to 10000 physical 4DF rows required')
    month = date.fromisoformat(source['income_month'] + '-01')
    report_type = source['report_type']
    if month < date(2026, 7, 1) or report_type not in {'original', 'new', 'correction'}:
        raise FormFieldError('Unsupported native 4DF version/type')
    if type(tax_office_code) is not str or re.fullmatch('[0-9]{4}', tax_office_code) is None:
        raise FormFieldError('Four-digit tax office code required')
    number = _integer(document_number, 'document_number', 1, 999999)
    scalar = _header('4df', header, month)
    scalar.pop('HZ')
    scalar[{'original':'HZ', 'new':'HZN', 'correction':'HZU'}[report_type]] = '1'
    fields = field_contract('4df')['fields']
    tags = {f['key']: f['xml_tag'] for f in fields if f['section'] == 'rows'}
    grouped = defaultdict(list)
    for row in source['rows']:
        grouped[(row['employee_id'], row['values'].get('correction_marker'))].append(row)
    for group in grouped.values():
        financial = [r for r in group if r['role'] == 'financial']
        extra = [r for r in group if r['role'] == 'additional_relief_candidate']
        if len(financial) != 1 or len(extra) > 1 or len(group) != len(financial) + len(extra):
            raise FormFieldError('Each 4DF employee/action requires one monetary owner')
        if extra and (financial[0]['values'].get('tax_relief_code') != '02'
                or extra[0]['values'].get('tax_relief_code') != '04'
                or extra[0]['values'].get('taxpayer_identity') != financial[0]['values']['taxpayer_identity']
                or extra[0]['provenance'].get('decision_id') != financial[0]['provenance']['decision_id']):
            raise FormFieldError('Combined PSP extra row must match its financial owner')
    mapped = []
    physical_totals = {key: D(0) for key in MONEY_FIELDS}
    signed_totals = dict(physical_totals)
    dependencies = set(source['unresolved_dependencies']) | {'FULL_COMPANY_REPORT_SOURCE_COVERAGE'}
    for row in source['rows']:
        values = row['values']
        marker = values.get('correction_marker')
        if (report_type == 'original' and marker is not None
                or report_type != 'original' and (type(marker) is not int or marker not in {0, 1})):
            raise FormFieldError('4DF row marker contradicts document type')
        if row['role'] == 'financial':
            result = map_review_row('4df', values, reporting_month=source['income_month'], report_type=report_type)
            dependencies.update(result['unresolved_dependencies'])
            mapped.append(result['xml_fields'])
            for key in MONEY_FIELDS:
                value = D(values[key])
                physical_totals[key] += value
                signed_totals[key] += value * (-1 if marker == 1 else 1)
        else:
            allowed = {'taxpayer_identity', 'income_code', 'tax_relief_code'} | ({'correction_marker'} if report_type != 'original' else set())
            if set(values) != allowed or values['income_code'] != '101' or values['tax_relief_code'] != '04':
                raise FormFieldError('Additional PSP row must omit all six financial amounts and dates')
            mapped.append({tags[key]: str(value) for key, value in values.items()})
    expected = {key: D(source['source_totals'][key]) for key in MONEY_FIELDS}
    if signed_totals != expected:
        raise FormFieldError('4DF rendered rows disagree with source reconciliation')
    for field in fields:
        if field['section'] == 'totals':
            # Physical row sums and correction economic deltas are different.
            # The latter is reported separately, never disguised as row totals.
            scalar[field['xml_tag']] = format(physical_totals[field['key']], '.2f')
    transport = dict(TIN=scalar['HTIN'], C_DOC='J05', C_DOC_SUB='104', C_DOC_VER='11', C_DOC_TYPE='0',
        C_DOC_CNT=number, C_REG=str(int(tax_office_code[:2])), C_RAJ=str(int(tax_office_code[2:])),
        PERIOD_MONTH=str(month.month), PERIOD_TYPE='1', PERIOD_YEAR=str(month.year),
        C_STI_ORIG=tax_office_code, C_DOC_STAN={'original':'1','new':'2','correction':'3'}[report_type],
        D_FILL=scalar['HFILL'])
    root = ET.Element('DECLAR')
    head, body = ET.SubElement(root, 'DECLARHEAD'), ET.SubElement(root, 'DECLARBODY')
    structure = form_structure('4df')
    for tag in _elements(structure['header']):
        if tag in transport:
            ET.SubElement(head, tag).text = transport[tag]
    for tag in _elements(structure['body']):
        if tag in scalar:
            ET.SubElement(body, tag).text = scalar[tag]
        for index, row in enumerate(mapped, 1):
            if tag in row:
                ET.SubElement(body, tag, ROWNUM=str(index)).text = row[tag]
    document = ET.tostring(root, encoding='utf-8', xml_declaration=True)
    validation = validate_electronic_structure('4df', document)
    return dict(validation, status='INTERNAL_CANDIDATE_NOT_FOR_FILING', official_generation='BLOCKED',
        statutory_mapping_approved=False, xml=document, document_sha256=sha256(document).hexdigest(),
        projection_sha256=packet['packet_sha256'], row_count=len(mapped),
        physical_row_totals={key:format(value,'.2f') for key,value in physical_totals.items()},
        signed_reconciliation={key:format(value,'.2f') for key,value in signed_totals.items()},
        unresolved_dependencies=sorted(dependencies),
        unprojected_sections={'section_ii':{'field_count':46,'status':'ACTIVITY_SOURCE_AND_APPLICABILITY_PENDING'},
                              'section_iii':{'field_count':13,'status':'ACTIVITY_SOURCE_AND_APPLICABILITY_PENDING'}})

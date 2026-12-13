"""Read-only, dated Section II evidence for legal entities correcting pre-2021 quarters.

The archive supplies the statement, its independently retained digest and the original
document bytes. This adapter does not treat an uploaded receipt as proof of acceptance.
It never changes payroll, creates a predecessor, or files the comparison XML.
"""
from calendar import monthrange
from datetime import date
from hashlib import sha256
import json
import re
import xml.etree.ElementTree as ET

from sqlalchemy import select

from app.models.company import Company
from app.models.payroll import PayrollPeriod
from app.models.payroll_regulatory_report import PayrollRegulatoryReport as Report
from app.services.payroll_regulatory_4df_activities import ActivityEvidence, _amount, _object
from app.services.payroll_regulatory_form_document import _elements, _header
from app.services.payroll_regulatory_form_fields import FormFieldError, _date, _integer, field_contract
from app.services.payroll_regulatory_xsd_contract import form_structure, validate_electronic_structure
from app.services.payroll_tax_policy_correction_source import source_hash


_V11_FROM = date(2026, 7, 17)
_LEVY_FIELDS = {'gross_accrued', 'gross_paid', 'levy_accrued', 'levy_remitted'}
_PIT_FIELDS = {'pit_accrued', 'pit_remitted'}


def _require(test, message):
    if not test:
        raise FormFieldError(message)


def _exact(value, keys):
    _require(type(value) is dict and set(value) == keys, 'Incomplete or unexpected legacy source fields')


def _decode(raw):
    try:
        _require(type(raw) is bytes and 0 < len(raw) <= 65536, 'Invalid archive index size')
        return json.loads(raw.decode('utf-8'), object_pairs_hook=_object)
    except (ValueError, RecursionError):
        raise FormFieldError('Invalid or ambiguous legacy archive entry') from None


def _read(packet):
    # Each dated extract references one separately retained original. Amounts
    # are read only from the extracts, never supplied by a returned XML file.
    _require(type(packet) is ActivityEvidence and type(packet.statement) is bytes
             and 0 < len(packet.statement) <= 65536 and type(packet.documents) is dict
             and len(packet.documents) == 8 and type(packet.expected_sha256) is str
             and sha256(packet.statement).hexdigest() == packet.expected_sha256,
             'Four distinct extracts, originals and a fingerprinted historical manifest required')
    data = _decode(packet.statement)
    _exact(data, {'schema', 'company_id', 'report_id', 'employer', 'period', 'quarter',
                  'previous', 'receipt', 'current', 'header'})
    _require(data['schema'] == '4df-legacy-levy-correction-v1', 'Unsupported legacy manifest version')
    for digest, raw in packet.documents.items():
        _require(type(digest) is str and type(raw) is bytes and 0 < len(raw) <= 20000000
                 and sha256(raw).hexdigest() == digest and digest != packet.expected_sha256,
                 'Historical document bytes differ from the archive manifest')
    used = set()
    for role, keys in (
        ('previous', {'issued_on', 'layout', 'amounts'}),
        ('receipt', {'received_on', 'previous_sha256'}),
        ('current', {'issued_on', 'layout', 'amounts', 'previous_sha256'}),
        ('header', {'declaration', 'tax_office_code'}),
    ):
        digest = data[role]
        _require(type(digest) is str and digest in packet.documents, 'Missing legacy extract')
        row = _decode(packet.documents[digest])
        _exact(row, keys | {'role', 'document_sha256', 'period', 'employer'})
        _require(row['role'] == role and type(row['document_sha256']) is str
                 and row['employer'] == data['employer'] and row['period'] == data['period'],
                 'Historical archive role, period or employer differs')
        used.update((digest, row['document_sha256']))
        data[role] = row
    _require(used == set(packet.documents), 'Missing, repeated or unrelated legacy source')
    _require(all(data[key]['previous_sha256'] == data['previous']['document_sha256']
                 for key in ('receipt', 'current')), 'Receipt and correction must reference the prior document')
    return data


def _amounts(row):
    # The archived 1DF levy line used 4a/4 for the levy. Never duplicate those
    # values as PIT, and never manufacture a zero for missing PIT columns.
    layout = row['layout']
    _require(layout in ('levy_only', 'documented_six'), 'Unknown legacy amount layout')
    names = _LEVY_FIELDS if layout == 'levy_only' else _LEVY_FIELDS | _PIT_FIELDS
    _exact(row['amounts'], names)
    return {key: _amount(row['amounts'][key]) for key in sorted(names)}


def _comparison(doc, period, company_name):
    header = doc['header']['declaration']
    _require(type(header) is dict and not {'company_name', 'company_tax_number'} & header.keys(),
             'Employer identity must come from the persisted scope')
    filing = _date(header.get('filing_date'), 'filing_date')
    before = _date(doc['previous']['issued_on'], 'previous.issued_on')
    received = _date(doc['receipt']['received_on'], 'receipt.received_on')
    revised = _date(doc['current']['issued_on'], 'current.issued_on')
    _require(filing >= _V11_FROM and before >= date(2015, 4, 1)
             and period.end_date < before <= received <= revised <= filing,
             'Unsupported submission edition or contradictory document chronology')
    old, new = _amounts(doc['previous']), _amounts(doc['current'])
    if _PIT_FIELDS & old.keys():
        _require(before >= date(2021, 1, 1), 'A legacy 1DF levy row cannot establish separate PIT amounts')
    _require(old != new, 'An unchanged historical line cannot be excluded and replaced')
    code = doc['header']['tax_office_code']
    _require(type(code) is str and re.fullmatch('[0-9]{4}', code), 'Four-digit tax office code required')
    number = _integer(header.get('report_number'), 'report_number', 1, 9999)
    values = _header('4df', dict(header, company_name=company_name,
                     company_tax_number=period.edrpou), period.start_date)
    values.pop('HZ')
    values['HZU'] = '1'
    tags = field_contract('4df')['fields']
    cells = {}
    for prefix, amounts in (('R0207', new), ('R0208', old)):
        columns = {f['key']: f['xml_tag'] for f in tags if f['xml_tag'].startswith(prefix)}
        _require(columns.keys() == _LEVY_FIELDS | _PIT_FIELDS, 'Incomplete historical form contract')
        cells.update({columns[k]: v for k, v in amounts.items()})
    values.update(cells)
    transport = dict(TIN=values['HTIN'], C_DOC='J05', C_DOC_SUB='104', C_DOC_VER='11', C_DOC_TYPE='0',
                     C_DOC_CNT=number, C_REG=str(int(code[:2])), C_RAJ=str(int(code[2:])),
                     PERIOD_MONTH=values['HZM'], PERIOD_TYPE='1', PERIOD_YEAR=values['HZY'],
                     C_STI_ORIG=code, C_DOC_STAN='3', D_FILL=values['HFILL'])
    structure = form_structure('4df')
    root = ET.Element('DECLAR')
    for name, part, fields in (('DECLARHEAD', 'header', transport), ('DECLARBODY', 'body', values)):
        container = ET.SubElement(root, name)
        for tag in _elements(structure[part]):
            if tag in fields:
                ET.SubElement(container, tag).text = fields[tag]
    xml = ET.tostring(root, encoding='utf-8', xml_declaration=True)
    metadata = dict(validate_electronic_structure('4df', xml), section_ii=cells,
                    source_dates=dict(previous=before.isoformat(), receipt=received.isoformat(),
                                      current=revised.isoformat(), filing=filing.isoformat()))
    return metadata, xml


async def review_legacy_levy(db, *, company_id, report_id, packet):
    """Project a pre-2021 quarter onto its last month, never a modern payroll artifact."""
    _require(all(type(x) is int and x > 0 for x in (company_id, report_id)), 'Invalid historical draft scope')
    with db.no_autoflush:
        record = (await db.execute(select(
            Report.revision, PayrollPeriod.id, PayrollPeriod.status, PayrollPeriod.start_date,
            PayrollPeriod.end_date, PayrollPeriod.year, PayrollPeriod.month, Company.name, Company.edrpou,
        ).select_from(Report).join(Company, Company.id == Report.company_id).join(
            PayrollPeriod, (PayrollPeriod.id == Report.payroll_period_id)
            & (PayrollPeriod.company_id == Report.company_id)
        ).where(Report.id == report_id, Report.company_id == company_id, Report.report_kind == '4df',
                Report.status == 'draft', Report.generated_at.is_(None), Report.generated_by.is_(None)))).one_or_none()
    _require(record is not None, 'Historical 4DF draft not found')
    _require(record.status == 'finalized' and 2015 <= record.year <= 2020 and record.month in (3, 6, 9, 12)
             and record.start_date == date(record.year, record.month, 1)
             and record.end_date == date(record.year, record.month, monthrange(record.year, record.month)[1]),
             'A finalized quarter-end month of 2015–2020 is required')
    doc = _read(packet)
    period = record.start_date.strftime('%Y-%m')
    _require(type(doc['company_id']) is int and doc['company_id'] == company_id
             and type(doc['report_id']) is int and doc['report_id'] == report_id
             and type(doc['quarter']) is int and doc['quarter'] * 3 == record.month
             and doc['period'] == period and doc['employer'] == record.edrpou,
             'Legacy documents do not match the employer, draft or quarter')
    metadata, xml = _comparison(doc, record, record.name)
    scope = dict(company_id=company_id, report_id=report_id, revision=record.revision,
                 period_id=record.id, period=period, quarter=doc['quarter'], employer=record.edrpou)
    metadata.update(draft_scope=scope, manifest_sha256=packet.expected_sha256,
                    source_sha256={k: doc[k]['document_sha256'] for k in ('previous', 'receipt', 'current')},
                    header_sha256=doc['header']['document_sha256'], report_type='correction', regulator_accepted=False,
                    status='INTERNAL_REVIEW_ONLY', unresolved_dependencies=[
                        'PRIOR_RETURN_AND_RECEIPT_AUTHENTICITY', 'HISTORICAL_AMOUNT_AND_COLUMN_REVIEW',
                        'FILING_DATE_AND_CORRECTION_ELIGIBILITY', 'OFFICER_AND_ISSUER_AUTHORITY',
                        'INDEPENDENT_RULE_AND_MAPPING_APPROVAL'])
    return dict(metadata, xml=xml, review_sha256=source_hash(metadata))


async def verify_legacy_levy(db, *, candidate, **inputs):
    """Rebuild from the reviewer's original archived bytes, independent of the returned XML."""
    expected = await review_legacy_levy(db, **inputs)
    _require(type(candidate) is dict and type(candidate.get('xml')) is bytes and candidate == expected
             and source_hash({k: v for k, v in candidate.items() if k not in ('xml', 'review_sha256')})
             == expected['review_sha256'], 'Historical review differs from the draft and source documents')
    return True

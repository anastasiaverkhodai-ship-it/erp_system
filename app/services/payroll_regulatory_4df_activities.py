"""Review separately supplied 4DF activity statements against retained payroll.

No authorization is inferred from hashes. This reader cannot file a document,
modify an artifact, mark a decision approved or manufacture absent activity.
"""
from collections import defaultdict
from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from hashlib import sha256
import json
import re
import xml.etree.ElementTree as ET

from app.services.payroll_regulatory_artifact_service import read_regulatory_artifact
from app.services.payroll_regulatory_form_document import _elements
from app.services.payroll_regulatory_form_fields import FormFieldError, field_contract
from app.services.payroll_regulatory_xsd_contract import form_structure, validate_electronic_structure
from app.services.payroll_tax_policy_correction_source import source_hash


@dataclass(frozen=True)
class ActivityEvidence:
    statement: bytes
    expected_sha256: str
    documents: dict[str, bytes]


PREFIX = {'interest': 1, 'lottery': 3, 'prisoner_of_war_work': 5, 'historical_military_levy': 7}
GRANT_CODES = {'paid_amount': '201', 'used_otherwise': '202', 'returned_misused': '203'}
GRANT_AMOUNTS = {'contract_amount', 'used_as_intended', 'returned_total', *GRANT_CODES}
GRANT_DATES = {'agreement_date', 'deadline', 'performed_on'}


def _require(condition, message):
    if not condition:
        raise FormFieldError(message)


def _keys(row, expected):
    _require(type(row) is dict and set(row) == set(expected), 'Missing or unexpected activity fields')


def _object(pairs):
    result = dict(pairs)
    _require(len(result) == len(pairs), 'Duplicate activity statement key')
    return result


def _amount(raw):
    _require(type(raw) is str and re.fullmatch(r'(?:0|[1-9][0-9]{0,15})\.[0-9]{2}', raw),
             'Nonnegative documented amount with two decimals required')
    return raw


def _identity(value):
    _require(type(value) is str and re.fullmatch(r'[0-9]{9,10}|[АБВГДЕЄЖЗИІКЛМНОПРСТУФХЦЧШЩЮЯ]{2}[0-9]{6}', value),
             'Documented individual identifier required')
    return value


def _date(value):
    try:
        result = date.fromisoformat(value)
    except (ValueError, TypeError):
        raise FormFieldError('Invalid grant date') from None
    _require(result.isoformat() == value and 1900 <= result.year <= 2099, 'Invalid grant date')
    return result


def _bound_document(digest, documents, used):
    _require(type(digest) is str and digest in documents, 'Missing activity document')
    if digest in used:
        return
    raw = documents[digest]
    _require(type(raw) is bytes and raw and sha256(raw).hexdigest() == digest,
             'Altered activity document')
    used.add(digest)


def _period(period, quarter, report_type):
    _require(report_type in ('original','new','correction'), 'Invalid activity report type')
    _require(type(period) is str and re.fullmatch('[0-9]{4}-[0-9]{2}', period), 'Invalid activity period')
    month = _date(period + '-01')
    if month.year < 2021:
        _require(report_type == 'correction' and type(quarter) is int and quarter in (1,2,3,4)
                 and month.month == quarter * 3, 'Pre-2021 correction requires the actual quarter end')
    else:
        _require(quarter is None and month >= date(2026,7,1), 'Unverified reporting edition or quarter')
    return month


def _map_grants(entries, controls, tags, documents, used):
    expected = defaultdict(Decimal)
    actual = {}
    mapped = {}
    for entry in entries:
        _keys(entry, {'basis_sha256', *tags})
        _bound_document(entry['basis_sha256'], documents, used)
        key = (_identity(entry['taxpayer_identity']), entry['agreement_number'], entry['agreement_date'])
        for name in ('agreement_number', 'purpose'):
            value = entry[name]
            _require(type(value) is str and 0 < len(value) <= 1024 and value == value.strip()
                     and value.isprintable(), 'Grant contract and purpose must be documented')
        dates = {name:_date(entry[name]) for name in GRANT_DATES}
        _require(dates['deadline'] >= dates['agreement_date'] and dates['performed_on'] >= dates['agreement_date'],
                 'Grant dates predate the agreement')
        _require(key not in mapped, 'Duplicate grant agreement')
        amounts = {name:Decimal(_amount(entry[name])) for name in GRANT_AMOUNTS}
        _require(amounts['returned_misused'] <= amounts['returned_total'], 'Misused return exceeds total returns')
        mapped[key] = {tag:dates[name].strftime('%d%m%Y') if name in dates else entry[name]
                       for name,tag in tags.items()}
        for name,code in GRANT_CODES.items():
            if amounts[name]:
                expected[key[0],code] += amounts[name]
        _require(any(amounts[name] for name in GRANT_CODES), 'No evidenced grant activity in this period')
    for row in controls:
        _keys(row, {'basis_sha256','taxpayer_identity','income_code','gross_accrued','gross_paid'})
        _bound_document(row['basis_sha256'], documents, used)
        code = row['income_code']
        _require(code in GRANT_CODES.values(), 'Section I grant code required')
        key = (_identity(row['taxpayer_identity']), code)
        _require(key not in actual, 'One documented section I aggregate per recipient and code required')
        accrued, paid = (_amount(row[k]) for k in ('gross_accrued','gross_paid'))
        _require(accrued == paid, 'Different section I accrual and payment require separate review')
        actual[key] = Decimal(paid)
    _require(dict(expected) == actual, 'Grant reconciliation with section I failed')
    return mapped


def _read(evidence, *, employer, period, report_type, quarter, reference):
    _require(isinstance(evidence, ActivityEvidence) and type(evidence.statement) is bytes
             and 0 < len(evidence.statement) <= 4_000_000 and type(evidence.documents) is dict
             and sha256(evidence.statement).hexdigest() == evidence.expected_sha256,
             'A fingerprinted external activity statement is required')
    try:
        data = json.loads(evidence.statement.decode('utf-8'), object_pairs_hook=_object)
    except (UnicodeError, json.JSONDecodeError, RecursionError):
        raise FormFieldError('Invalid activity statement') from None
    _keys(data, {'schema','employer','period','quarter','reference','scope_basis_sha256','section_ii',
                 'grants','section_i_grant_controls'})
    _require(data['schema'] == '4df-activity-evidence-v1' and data['employer'] == employer
             and data['period'] == period and data['reference'] == reference
             and type(data['quarter']) is type(quarter) and data['quarter'] == quarter,
             'Activity evidence belongs to a different employer, period or report')
    version = _period(period, quarter, report_type)
    historical = version.year < 2021
    used = set()
    _bound_document(data['scope_basis_sha256'], evidence.documents, used)
    fields = field_contract('4df')['fields']
    section = data['section_ii']
    # Each applicable category has either evidence or an explicit null covered
    # by the scope document. A missing key never means zero or not applicable.
    kinds = {'historical_military_levy'} if historical else set(PREFIX) - {'historical_military_levy'}
    _keys(section, kinds)
    totals = {}
    for name in sorted(kinds):
        row = section[name]
        if row is None:
            continue
        tags = {f['key']:f['xml_tag'] for f in fields if f['xml_tag'].startswith(f'R02{PREFIX[name]:02}')}
        _keys(row, {'basis_sha256', *tags})
        _bound_document(row['basis_sha256'], evidence.documents, used)
        totals[name] = {tag:_amount(row[k]) for k,tag in tags.items()}
    for key in ('grants','section_i_grant_controls'):
        _require(type(data[key]) is list and len(data[key]) <= 10000 and (not historical or not data[key]),
                 'Grant activity outside supported scope')
    tags = {f['key']:f['xml_tag'] for f in fields if f['section']=='section_iii' and f['key']!='correction_marker'}
    grants = _map_grants(data['grants'], data['section_i_grant_controls'], tags, evidence.documents, used)
    _require(used == set(evidence.documents), 'Unlinked activity evidence')
    return totals, grants


def project_activities(current, *, employer, period, reference, report_type='original', quarter=None,
                       previous=None, previous_reference=None, receipt=None, receipt_sha256=None):
    """Project full-state changes. References and receipt bytes are evidence for review only."""
    _require(type(employer) is str and re.fullmatch('[0-9]{8}',employer), 'Legal entity EDRPOU required')
    _require(type(reference) is str and re.fullmatch('[0-9a-f]{64}',reference), 'Missing report reference')
    scope = dict(employer=employer,period=period,quarter=quarter,report_type=report_type)
    new, grants = _read(current, reference=reference, **scope)
    old, prior = {}, {}
    correction = report_type != 'original'
    if correction:
        _require(isinstance(previous,ActivityEvidence) and type(previous_reference) is str and re.fullmatch('[0-9a-f]{64}', previous_reference)
                 and previous_reference != reference and type(receipt) is bytes and receipt
                 and sha256(receipt).hexdigest() == receipt_sha256,
                 'Correction requires predecessor and receipt evidence')
        old, prior = _read(previous, reference=previous_reference, **scope)
        _require(receipt_sha256 not in {*previous.documents,*current.documents,
                                        previous.expected_sha256,current.expected_sha256},
                 'Receipt must be a separate document')
    else:
        _require(all(v is None for v in (previous,previous_reference,receipt,receipt_sha256)),
                 'Original activity cannot exclude rows')
    cells = {}
    for kind in sorted(set(old) | set(new)):
        if old.get(kind) == new.get(kind):
            continue
        if kind in old:
            prefix = f'R02{PREFIX[kind]+1:02}'
            cells.update({prefix+tag[5:]:value for tag,value in old[kind].items()})
        cells.update(new.get(kind,{}))
    rows = []
    for source, other, marker in ((prior, grants, '1'), (grants, prior, '0')):
        for key in sorted(source):
            if source[key] != other.get(key):
                row = source[key].copy()
                if correction:
                    row['T3RXXXXG11'] = marker
                rows.append(dict(row_number=len(rows)+1, cells=row))
    result = dict(scope, schema='4df-activity-review-v1', reference=reference,
                  previous_reference=previous_reference, receipt_sha256=receipt_sha256,
                  statement_sha256=current.expected_sha256, evidence_sha256=sorted(current.documents),
                  previous_statement_sha256=previous.expected_sha256 if previous else None,
                  section_ii=cells, section_iii=rows, has_grant_scope=bool(grants or prior),
                  official_generation='BLOCKED', regulator_accepted=False, statutory_mapping_approved=False,
                  status='INTERNAL_REVIEW_ONLY')
    return dict(result, projection_sha256=source_hash(result))


async def review_retained_activities(db, *, company_id, artifact_id, current, previous=None,
                                     receipt=None, receipt_sha256=None):
    """Rebuild from the protected ERP artifact. Never mutate the retained bytes."""
    native = await read_regulatory_artifact(db, company_id=company_id, artifact_id=artifact_id)
    xml = bytes(native.xml_bytes)
    validate_electronic_structure('4df',xml)
    root = ET.fromstring(xml)
    body = root.find('DECLARBODY')
    employer = body.findtext('HTIN')
    period = native.manifest['emitted_packet']['income_month']
    result = project_activities(current, employer=employer, period=period, reference=native.artifact_sha256,
        report_type=native.document_type, previous=previous, previous_reference=native.previous_sha256,
        receipt=receipt, receipt_sha256=receipt_sha256)
    unresolved = set(native.manifest['render']['unresolved_dependencies'])
    unresolved.add('INDEPENDENT_ACTIVITY_AND_SOURCE_REVIEW')
    # The payroll artifact has code 101 only. A 201/202/203 control proves
    # arithmetic, not a fully mapped Section I income or actual tax liability.
    if result['has_grant_scope']:
        unresolved.add('NATIVE_GRANT_SECTION_I_IDENTITIES_TAXES_AND_PAYMENTS')
        return dict(projection=result, xml=None, official_generation='BLOCKED',
                    status='INTERNAL_REVIEW_INCOMPLETE', statutory_mapping_approved=False,
                    unresolved_dependencies=sorted(unresolved))
    tags = [field['xml_tag'] for field in field_contract('4df')['fields']
            if field['section'] in ('section_ii','section_iii')]
    _require(not any(node.tag in tags for node in body), 'Existing activity cannot be overwritten')
    order = list(_elements(form_structure('4df')['body']))
    for tag,amount in result['section_ii'].items():
        _require(tag in tags, 'Unknown aggregate field')
        ET.SubElement(body,tag).text = amount
    body[:] = sorted(body, key=lambda node:order.index(node.tag))
    candidate = ET.tostring(root, encoding='utf-8', xml_declaration=True)
    validation = validate_electronic_structure('4df',candidate)
    return dict(projection=result, xml=candidate, validation=validation,
                official_generation='BLOCKED', status='INTERNAL_CANDIDATE_NOT_FOR_FILING',
                statutory_mapping_approved=False,
                retained_xml_sha256=native.xml_sha256, unresolved_dependencies=sorted(unresolved))


def _match_projection(candidate, expected):
    # A caller can rewrite both the cells and their local digest. Use the
    # original source documents and receipt, not a hash supplied in the draft.
    try:
        valid = (type(candidate) is dict and candidate == expected
                 and source_hash(candidate) == source_hash(expected))
    except (ValueError, TypeError, ArithmeticError, RecursionError):
        valid = False
    _require(valid, 'Activity projection differs from its documented sources')


def verify_activity_projection(candidate, current, *, employer, period, reference,
                               report_type='original', quarter=None, previous=None,
                               previous_reference=None, receipt=None, receipt_sha256=None):
    """Check a candidate from source documents, including pre-2021 corrections."""
    expected = project_activities(current, employer=employer, period=period,
        reference=reference, report_type=report_type, quarter=quarter, previous=previous,
        previous_reference=previous_reference, receipt=receipt, receipt_sha256=receipt_sha256)
    _match_projection(candidate, expected)
    return True


async def verify_retained_activity_review(db, *, company_id, artifact_id, candidate, current,
                                          previous=None, receipt=None, receipt_sha256=None):
    """Recheck a returned internal candidate against retained data and evidence.

    A successful comparison confers no approval. Historical-only corrections
    have a separate document boundary and cannot reuse modern payroll XML.
    """
    expected = await review_retained_activities(db, company_id=company_id, artifact_id=artifact_id,
        current=current, previous=previous, receipt=receipt, receipt_sha256=receipt_sha256)
    _require(type(candidate) is dict and candidate.keys() == expected.keys(),
             'Activity review structure mismatch')
    _match_projection(candidate['projection'], expected['projection'])
    _require(type(candidate['xml']) is type(expected['xml']) and candidate['xml'] == expected['xml'],
             'Activity review XML differs from retained document and sources')
    def metadata(value):
        return {k: v for k, v in value.items() if k not in ('projection', 'xml')}
    _match_projection(metadata(candidate), metadata(expected))
    return True

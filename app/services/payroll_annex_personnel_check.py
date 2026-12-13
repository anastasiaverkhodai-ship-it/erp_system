"""Read-only comparison of retained original XML with current ERP personnel candidates.

A sibling draft can supply the independent personnel snapshot. It never proves
that the HR facts or the mapping were approved when the XML was retained.
"""
from collections import Counter
from hmac import compare_digest
import xml.etree.ElementTree as ET

from app.services.payroll_annex_retention import load_verified
from app.services.payroll_regulatory_d5_d6_workflow import digest, positive_id, valid_digest
from app.services.payroll_regulatory_form_fields import field_contract
from app.services.payroll_regulatory_personnel_snapshot import reconcile_saved_personnel


class AnnexPersonnelError(ValueError):
    """No personal details should be exposed by a comparison failure."""


def _require(ok):
    if not ok:
        raise AnnexPersonnelError("Annex and personnel sources cannot be matched")


def _sealed(value, key):
    return valid_digest(value.get(key)) and value[key] == digest({k: v for k, v in value.items() if k != key})


def _compare_rows(kind, xml_bytes, row_count, rows):
    """Compare every native physical cell at its original one-based row position."""
    _require(type(row_count) is int and 0 < row_count == len(rows) <= 10000)
    tags = {f['key']: f['xml_tag'] for f in field_contract(kind)['fields'] if f['section'] == 'rows'}
    body = ET.fromstring(xml_bytes).find('DECLARBODY')
    _require(body is not None and body.findtext('HZ') == '1'
             and body.find('HZN') is None and body.find('HZU') is None)
    actual = [{} for _ in rows]
    allowed = set(tags.values())
    for cell in body:
        if cell.tag not in allowed:
            _require('ROWNUM' not in cell.attrib)
            continue
        token = cell.get('ROWNUM', '')
        _require(token.isascii() and token.isdigit() and len(token) <= 5 and not token.startswith('0'))
        index = int(token) - 1
        _require(0 <= index < row_count and cell.tag not in actual[index]
                 and type(cell.text) is str and cell.text)
        actual[index][cell.tag] = cell.text

    checked = 0
    shapes = {}
    for number, row in enumerate(rows):
        native = row['physical_xml_candidates']
        _require(tags['insured_identity'] in native and set(native) <= allowed
                 and all(value and actual[number].get(tag) == value for tag, value in native.items()))
        checked += len(native)
        # Native rows can have different sets of optional fields. A native
        # subset must identify only its own XML row, even across shapes.
        shape = tuple(sorted(native))
        shapes.setdefault(shape, set()).add(tuple(native[tag] for tag in shape))
    for shape, signatures in shapes.items():
        seen = Counter(tuple(row.get(tag) for tag in shape) for row in actual)
        _require(all(seen[signature] == 1 for signature in signatures))
    return dict(rows_compared=row_count, matched_candidate_cells=checked,
                unverified_declared_cells=sum(map(len, actual)) - checked)


def _personnel_rows(packet, witness, report_id):
    scope = packet['preview']['draft_scope']
    kind = scope['kind']
    _require(witness['schema'] == 'payroll-personnel-source-comparison-v1'
             and _sealed(witness, 'comparison_sha256') and witness['company_id'] == scope['company_id']
             and witness['payroll_period_id'] == scope['period_id'] and witness['kind'] == kind
             and witness['report_id'] == report_id and witness['review_only'] is True
             and witness['official_generation'] == 'BLOCKED' and witness['statutory_mapping_approved'] is False
             and witness['historical_personnel_projection_verified'] is False
             and (report_id != scope['report_id'] or witness['report_revision'] == scope['revision']))
    sources = witness['current_personnel_packets']
    _require(sources and (kind == 'd5' or len(sources) == 1))
    rows = []
    previous_event = 0
    for source in sources:
        _require(source['schema'] == 'payroll-personnel-physical-candidates-v1'
                 and _sealed(source, 'packet_sha256') and source['company_id'] == scope['company_id']
                 and source['kind'] == kind and source['reporting_month'] == scope['reporting_month']
                 and source['form_code'] == packet['preview']['form_code']
                 and all(source[k] == packet[k] for k in
                         ('field_contract_sha256', 'schema_sha256', 'common_types_sha256'))
                 and source['review_only'] is True and source['statutory_mapping_approved'] is False
                 and source['status'] == 'INTERNAL_CANDIDATES' and source['official_generation'] == 'BLOCKED')
        if kind == 'd5':
            _require(len(source['rows']) == 1 and source['employment_event_id'] > previous_event)
            previous_event = source['employment_event_id']
        else:
            _require(source['payroll_period_id'] == scope['period_id'])
        rows.extend(source['rows'])
    return rows


async def compare_personnel(db, *, company_id, personnel_report_id, trusted_sha256,
                            archive_id=None, source_report_id=None,
                            correction_snapshot_id=None):
    """Report only counts, scope and evidence digests. Never write into a source or an archive."""
    _require((archive_id is None) != (source_report_id is None))
    for ident in (company_id, archive_id if archive_id is not None else source_report_id, personnel_report_id):
        positive_id(ident, 'scope')
    _require(valid_digest(trusted_sha256) and not (db.new or db.dirty or db.deleted))
    saved, packet, xml = await load_verified(db, company_id=company_id, archive_id=archive_id,
                                             report_id=source_report_id)
    _require(saved.company_id == company_id
             and (saved.id == archive_id if archive_id is not None else saved.report_id == source_report_id)
             and compare_digest(saved.archive_sha256, trusted_sha256))
    _require(packet['document_type'] == 'original')
    preview = packet['preview']
    scope = preview['draft_scope']
    _require(scope['company_id'] == company_id and scope['report_id'] == saved.report_id
             and scope['kind'] in ('d1', 'd5', 'd6') and preview['official_generation'] == 'BLOCKED'
             and preview['statutory_mapping_approved'] is False and preview['regulator_accepted'] is False)
    witness = await reconcile_saved_personnel(
        db, company_id=company_id, payroll_period_id=scope['period_id'], report_id=personnel_report_id,
        kind=scope['kind'], correction_snapshot_id=correction_snapshot_id)
    rows = _personnel_rows(packet, witness, personnel_report_id)
    coverage = _compare_rows(scope['kind'], xml, preview['row_count'], rows)
    return dict(company_id=company_id, archive_id=saved.id, personnel_report_id=personnel_report_id,
                kind=scope['kind'], archive_sha256=saved.archive_sha256,
                comparison_sha256=witness['comparison_sha256'], **coverage,
                scope='SAME_DRAFT' if saved.report_id == personnel_report_id else 'SIBLING_DRAFT',
                status='CURRENT_PERSONNEL_CANDIDATE_CELLS_MATCH', review_only=True,
                header_and_totals_verified=False, historical_personnel_projection_verified=False,
                statutory_mapping_approved=False, regulator_accepted=False, official_generation='BLOCKED')

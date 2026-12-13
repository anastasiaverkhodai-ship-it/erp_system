"""Read the immutable J0510411 section I contract, without live data or rendering."""
from datetime import date
import re

from app.services.payroll_regulatory_artifact_source import RegulatoryArtifactError
from app.services.payroll_regulatory_4df_native_projection import project_4df_replacement


# These are the physical tags retained by payroll-internal-xml-artifact-v1.
# Do not reinterpret history through a future field catalog or a new generator.
_MONEY = {
    'gross_accrued': '03A', 'gross_paid': '03', 'pit_accrued': '04A',
    'pit_remitted': '04', 'levy_accrued': '5A', 'levy_remitted': '5',
}
_FIELDS = {
    'taxpayer_identity': '02', **_MONEY, 'income_code': '05',
    'hire_date': '06D', 'termination_date': '07D',
    'tax_relief_code': '08', 'correction_marker': '09',
}
_BODY_HEADER = frozenset('HZ HZN HZU HZY HZM HNAME HTIN HFILL HKBOS HBOS HKBUH HBUH '
                         'HNUM HKATOTTG R00G01I R00G02I'.split())
_CANDIDATE = 'INTERNAL_CANDIDATE_NOT_FOR_FILING'


def _check(condition):
    if not condition:
        # Never include XML, employee identities or amounts in failure details.
        raise RegulatoryArtifactError('Retained 4DF financial rows or reconciliation mismatch')


def _amounts(cents):
    return {k: ('-' if n < 0 else '') + f'{abs(n)//100}.{abs(n)%100:02d}'
            for k, n in cents.items()}


def _packet_rows(packet):
    rows = packet['rows']
    _check(packet['status'] == _CANDIDATE and packet['missing_fields'] == []
           and type(rows) is list and 1 <= len(rows) <= 10000)
    correction = packet['report_type'] != 'original'
    physical = dict.fromkeys(_MONEY, 0)
    signed = physical.copy()
    groups, cells = {}, {}
    last = None
    for number, item in enumerate(rows, 1):
        employee, values, provenance = item['employee_id'], item['values'], item['provenance']
        marker = values.get('correction_marker')
        _check(type(employee) is int and employee > 0 and type(values) is dict
               and type(provenance) is dict and values['income_code'] == '101'
               and re.fullmatch(r'[0-9]{9,10}|[А-ЩЬЮЯЄІЇҐ]{2}[0-9]{6}', values['taxpayer_identity']))
        if correction:
            _check(type(marker) is int and marker in (0, 1))
            digest = packet['previous_packet_sha256' if marker else 'replacement_packet_sha256']
            _check(provenance['retained_packet_sha256'] == digest)
        else:
            _check('correction_marker' not in values and 'retained_packet_sha256' not in provenance)
        # Exclusions precede replacements for each changed employee.
        order = (employee, -(marker or 0))
        _check(last is None or order >= last)
        last = order
        group = groups.setdefault((employee, marker), [])
        if item['role'] == 'financial':
            _check(not group and set(_MONEY) <= values.keys() <= _FIELDS.keys())
            if 'tax_relief_code' in values:
                _check(values['tax_relief_code'] in ('01', '02', '03', '04'))
            for field in _MONEY:
                raw = values[field]
                _check(type(raw) is str and re.fullmatch(r'-?(0|[1-9][0-9]{0,20})\.[0-9]{2}', raw))
                cents = int(raw.replace('.', ''))
                physical[field] += cents
                signed[field] += -cents if marker == 1 else cents
        else:
            expected = {'taxpayer_identity', 'income_code', 'tax_relief_code'}
            if correction:
                expected.add('correction_marker')
            _check(item['role'] == 'additional_relief_candidate' and len(group) == 1
                   and set(values) == expected and values['tax_relief_code'] == '04'
                   and group[0]['values'].get('tax_relief_code') == '02'
                   and values['taxpayer_identity'] == group[0]['values']['taxpayer_identity']
                   and provenance['decision_id'] == group[0]['provenance']['decision_id'])
        group.append(item)
        for key, value in values.items():
            if key in ('hire_date', 'termination_date'):
                day = date.fromisoformat(value)
                _check(day.isoformat() == value and value[:7] == packet['income_month'])
                value = day.strftime('%d%m%Y')
            cells[('T1RXXXXG' + _FIELDS[key], str(number))] = str(value)
    _check(packet['source_totals'] == _amounts(signed))
    return groups, cells, _amounts(physical)


def _replacement_rows(original, emitted, current, changed):
    _check(emitted['source_totals_basis'] == 'SIGNED_CORRECTION_DELTA_NOT_XML_ROW_TOTAL'
           and emitted['replacement_packet_sha256'] == original['packet_sha256']
           and re.fullmatch('[0-9a-f]{64}', emitted['previous_packet_sha256'])
           and emitted['previous_packet_sha256'] != original['packet_sha256'])
    for employee in {key[0] for key in changed}:
        added = changed.get((employee, 0), [])
        removed = changed.get((employee, 1), [])
        _check([item['values'] | {'correction_marker': 0} for item in removed]
               != [item['values'] for item in added])
        expected = current.get((employee, None), [])
        _check(len(expected) == len(added))
        for source, item in zip(expected, added):
            _check(item == dict(source, values=dict(source['values'], correction_marker=0),
                                provenance=dict(source['provenance'],
                                                retained_packet_sha256=original['packet_sha256'])))


def verify_retained_financial(row, root):
    original = row.source_snapshot['original_packet']
    emitted, render = row.manifest['emitted_packet'], row.manifest['render']
    if row.document_type == 'original':
        _check(emitted == original)
    groups, cells, totals = _packet_rows(emitted)
    if row.document_type != 'original':
        current, _, _ = _packet_rows(original)
        _replacement_rows(original, emitted, current, groups)
    _check(render['form_code'] == 'J0510411' and render['structure_valid'] is True
           and render['status'] == _CANDIDATE and render['official_generation'] == 'BLOCKED'
           and render['statutory_mapping_approved'] is False
           and render['projection_sha256'] == emitted['packet_sha256']
           and type(render['row_count']) is int and render['row_count'] == len(emitted['rows'])
           and render['physical_row_totals'] == totals
           and render['signed_reconciliation'] == emitted['source_totals'])
    cells.update({('R01G' + suffix, None): totals[key] for key, suffix in _MONEY.items()})
    head, body = root
    _check(not root.attrib and not head.attrib and not body.attrib)
    for cell in head:
        _check(not cell.attrib and not len(cell)
               and not cell.tag.rsplit('}', 1)[-1].startswith(('T1R', 'R01G')))
    for cell in body:
        _check(not len(cell))
        if cell.tag in _BODY_HEADER:
            _check(not cell.attrib)
            continue
        _check(not cell.attrib or set(cell.attrib) == {'ROWNUM'})
        key = (cell.tag, cell.get('ROWNUM'))
        _check(key in cells and cells.pop(key) == cell.text)
    _check(not cells)


def verify_retained_replacement(previous, current):
    """Only the predecessor can attest the exact exclusions and unchanged employees."""
    try:
        expected = project_4df_replacement(
            previous.source_snapshot['original_packet'], current.source_snapshot['original_packet'],
            report_type=current.document_type,
        )
    except (KeyError, TypeError, ValueError, ArithmeticError) as exc:
        raise RegulatoryArtifactError('Retained 4DF predecessor projection mismatch') from exc
    _check(expected == current.manifest['emitted_packet'])

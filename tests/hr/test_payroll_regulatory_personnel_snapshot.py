"""SYNTHETIC tamper checks for retained-source comparisons."""
from types import SimpleNamespace
import pytest
from app.services.payroll_regulatory_personnel_snapshot import (
    PersonnelSnapshotError, _check_rows, _event_ids, _check_correction, digest, reconcile_saved_personnel,
)


def sources():
    ids = dict(employee_id=1, employment_contract_id=2, payroll_calculation_id=3)
    candidate = dict(ids, payload_json='SYNTHETIC-checked-evidence', row_code='SOURCE_EVIDENCE_V1')
    return [SimpleNamespace(row_no=1, **candidate)], [candidate], {'rows': [{'source_proof': ids}]}


def test_complete_native_membership():
    _check_rows(*sources())


@pytest.mark.parametrize('bad', ['order', 'code', 'payload', 'duplicate', 'employee', 'calculation', 'contract'])
def test_tampered_saved_financial_source_or_identity(bad):
    rows, expected, packet = sources()
    if bad == 'duplicate':
        rows *= 2
    elif bad == 'order':
        rows[0].row_no = 3
    elif bad == 'code':
        rows[0].row_code = 'OTHER'
    elif bad == 'payload':
        rows[0].payload_json = 'OTHER'
    else:
        key = {'employee': 'employee_id', 'calculation': 'payroll_calculation_id', 'contract': 'employment_contract_id'}
        packet['rows'][0]['source_proof'][key[bad]] += 1
    with pytest.raises(PersonnelSnapshotError):
        _check_rows(rows, expected, packet)


@pytest.mark.parametrize('multi', [False, True])
def test_rehashed_unrelated_correction_never_matches_the_rebuilt_projection(multi):
    projection = dict(official_generation='BLOCKED', active_calculation_ids=[11, 12] if multi else [11])
    params = dict(company_id=8, payroll_period_id=5, report_kind='d1',
        projection_sha256=digest(projection), projection_json='SYNTHETIC')
    if multi:
        params['scope_sha256'] = '8' * 64
    else:
        params.update(original_calculation_id=9, replacement_calculation_id=11)
    row = dict(params, projection=projection)
    _check_correction(row, params)
    with pytest.raises(PersonnelSnapshotError):
        _check_correction(None, params)
    forged = dict(projection, active_calculation_ids=[5])
    for change in (dict(company_id=9), dict(report_kind='4df'), dict(payroll_period_id=6),
                   dict(projection=forged), dict(projection=forged, projection_sha256=digest(forged))):
        with pytest.raises(PersonnelSnapshotError):
            _check_correction(dict(row, **change), params)


@pytest.mark.parametrize('bad', ['missing', 'empty', 'ambiguous', 'duplicate'])
def test_absent_or_ambiguous_events_never_form_a_declaration(bad):
    row = dict(source_table='employment_events', source_id=5, evidence_state='DATED')
    review = dict(snapshot=dict(records=[row], missing_source_tables=[]))
    assert _event_ids(review) == [5]
    if bad == 'missing':
        review['snapshot']['missing_source_tables'].append('employment_events')
    if bad == 'empty':
        row['source_table'] = 'hr_changes'
    if bad == 'ambiguous':
        row['evidence_state'] = 'AMBIGUOUS'
    if bad == 'duplicate':
        review['snapshot']['records'].append(row)
    with pytest.raises(PersonnelSnapshotError):
        _event_ids(review)


@pytest.mark.asyncio
@pytest.mark.parametrize('bad', [dict(company_id=True), dict(report_id=False), dict(payroll_period_id=0),
                                 dict(kind='4df'), dict(kind='d6', correction_snapshot_id=5)])
async def test_invalid_report_scope_rejected_before_access(bad):
    with pytest.raises(ValueError):
        await reconcile_saved_personnel(None, **(dict(company_id=3, report_id=5, payroll_period_id=4, kind='d1') | bad))

"""SYNTHETIC internal cell and coverage tests. No legal code or filing approval."""
from copy import deepcopy
from datetime import date

import pytest

from app.services.payroll_regulatory_form_fields import FormFieldError, map_review_row
from app.services.payroll_regulatory_personnel_projection import (
    _cells, _salary_cells, _check_binding, _d1_index, _d5, _d6, digest, project_documented_personnel,
)

FIRST = date(2026, 9, 1)


def salary():
    line = dict(id=45, payroll_calculation_id=7, source_salary_rate_id=41, amount='4000.00',
                currency_code='UAH', line_type='salary', source_effective_from='2026-09-01',
                source_effective_to='2026-09-30')
    source = dict(payroll_calculation_line_id=45, source_id=15, source_amount='4000.00',
                  income_effective_from='2026-09-01', income_effective_to='2026-09-30')
    control = dict(dated_sources=[source], payroll_calculation_id=7, statutory_line_id=5,
                   statutory_contribution_amount='880.00', dated_source_count=1,
                   dated_source_amount_total='4000.00', dated_source_coverage='present')
    row = dict(company_id=8, payroll_period_id=2, employee_id=17, employment_contract_id=18, review_only=True,
               payroll_calculation_id=7, gross_amount='4000.00', employer_contribution_amount='880.00',
               currency_code='UAH', usc_evidence=[dict(statutory_line_id=5, currency_code='UAH',
                    amount='880.00', base_amount='4000.00')])
    return row, [control], [line]


def d1():
    row, controls, _ = salary()
    scope = dict(company_id=8, payroll_period_id=2, report_kind='d1',
                 review_only=True, official_statutory_generation='BLOCKED', employer_contribution_total='880.00')
    return dict(company_id=8, payroll_period_id=2,
        native_financial_review=dict(scope, approved_normative_mapping=False, source_count=1,
                                     gross_total='4000.00', rows=[row]),
        native_dated_review=dict(scope, dated_controls=controls, dated_statutory_line_count=1,
            missing_dated_source_count=0, dated_provenance_status='COMPLETE', d1_financial_reconciliation='PASS'),
        rows=[dict(employee_id=17, employment_contract_id=18, payroll_calculation_id=7)])


def test_d1_traces_three_independently_reconciled_amounts_without_implying_a_category():
    binding = d1()
    assert _d1_index(binding)[1]['source_integrity'] == 'PASS'
    cells, issues = _salary_cells(*salary(), FIRST)
    assert not issues and cells == dict(gross_accrued='4000.00', usc_base='4000.00', usc_accrued='880.00',
                                       income_year=2026, income_month=9)
    result = _cells('d1', FIRST, cells | dict(gender='Ж', citizenship=0), {}, unresolved=[], retained_xml={})
    xml = result['physical_xml_candidates']
    assert xml['T1RXXXXG5'] == '0' and xml['T1RXXXXG16'] == xml['T1RXXXXG17'] == '4000.00'
    assert xml['T1RXXXXG20'] == '880.00' and 'T1RXXXXG6' not in xml
    assert 'insured_category' in result['missing_required_fields']
    assert 'D1_GENDER_ENCODING_OFFICIAL_CONFIRMATION' in result['unresolved_dependencies']
    with pytest.raises(FormFieldError, match='Missing required field'):
        map_review_row('d1', result['values'], reporting_month='2026-09')


@pytest.mark.parametrize('defect', ['duplicate', 'employee', 'company', 'period', 'usc', 'total', 'line', 'count', 'currency'])
def test_d1_incomplete_or_conflicting_membership_rejected(defect):
    b = d1()
    review = b['native_financial_review']
    row = review['rows'][0]
    if defect == 'duplicate':
        b['rows'] *= 2
    elif defect == 'employee':
        b['rows'][0]['employee_id'] += 1
    elif defect == 'company':
        row['company_id'] += 1
    elif defect == 'period':
        review['payroll_period_id'] += 1
    elif defect == 'usc':
        row['usc_evidence'][0]['amount'] = '880.01'
    elif defect == 'total':
        review['gross_total'] = '4000.01'
    elif defect == 'line':
        row['usc_evidence'][0]['statutory_line_id'] += 1
    elif defect == 'count':
        review['source_count'] += 1
    else:
        row['currency_code'] = 'USD'
    with pytest.raises(FormFieldError):
        _d1_index(b)


@pytest.mark.parametrize('defect', ['adjusted', 'mixed', 'prior', 'spans', 'multiple', 'missing', 'wrong-total'])
def test_d1_never_attributes_unresolved_period_or_base(defect):
    row, controls, earnings = salary()
    source = controls[0]['dated_sources'][0]
    if defect == 'adjusted':
        row['usc_evidence'][0]['base_amount'] = '9000.00'
    elif defect == 'mixed':
        earnings[0]['line_type'] = 'sick_pay'
    elif defect == 'prior':
        source.update(income_effective_from='2026-08-01', income_effective_to='2026-08-31')
    elif defect == 'spans':
        source.update(income_effective_from='2026-08-31')
    elif defect == 'multiple':
        controls *= 2
    elif defect == 'missing':
        earnings.clear()
    else:
        source['source_amount'] = '3999.99'
    cells, issues = _salary_cells(row, controls, earnings, FIRST)
    assert not cells and issues


@pytest.mark.parametrize('kind', ['d1', 'd5', 'd6'])
def test_no_backdating_or_unknown_additional_fields(kind):
    with pytest.raises(FormFieldError, match='Version 11'):
        _cells(kind, date(2026, 6, 1), {}, {}, unresolved=[], retained_xml={})
    with pytest.raises(FormFieldError, match='Unknown'):
        _cells(kind, FIRST, {'approved': True}, {}, unresolved=[], retained_xml={})
    with pytest.raises(FormFieldError, match='changed'):
        _cells(kind, FIRST, {'citizenship': 0}, {}, unresolved=[], retained_xml={'T1RXXXXG5': '1'})


@pytest.mark.parametrize('kind', ['d1', 'd5', 'd6'])
def test_rehashed_approval_or_cross_company_fails(kind):
    b = dict(schema=kind.upper() + '_NATIVE_PERSONNEL_SOURCE_BINDINGS_V1', company_id=1,
             statutory_mapping_approved=False, official_generation='BLOCKED')
    b['employment_event_id' if kind == 'd5' else 'payroll_period_id'] = 2
    _check_binding(dict(b, source_sha256=digest(b)), 1, kind, 2)
    for patch in [dict(company_id=3), dict(statutory_mapping_approved=True), dict(official_generation='OPEN')]:
        forged = b | patch
        with pytest.raises(FormFieldError):
            _check_binding(dict(forged, source_sha256=digest(forged)), 1, kind, 2)


def d5(event_kind='hire'):
    event = dict(employee_id=1, contract_id=2, company_id=5, employment_event_id=7,
                 effective_date='2026-09-01', event_kind=event_kind, source_sha256='1' * 64)
    fields = {'07': 2, '08': '0012345678', '09': 'Test Double Name',
              '10': dict(start='01092026' if event_kind == 'hire' else None,
                         end='01092026' if event_kind == 'termination' else None),
              '12': int(event_kind == 'transfer'), '13': 'SYNTHETIC profession', '14': '2419.2',
              '15': 'SYNTHETIC position', '16': 'SYNTHETIC documented order',
              '17': 'SYNTHETIC documented ground' if event_kind == 'termination' else None, '18': None}
    candidate = dict(identity=event, fields=fields)
    candidate.update(candidate_sha256=digest(candidate), official_row=False, normative_mapping='NOT_APPROVED')
    binding = dict(company_id=5, employment_event_id=7,
        native_event_projection=dict(source_binding='PERSISTED_POSTGRESQL_RECORDS_VERIFIED',
            statutory_field_mapping_approved=False, official_generation='BLOCKED', candidate=candidate,
            professional_evidence_id=8, persisted_erp_evidence_sha256=event['source_sha256']),
        personnel_binding={}, values={'citizenship': 1}, unresolved_dependencies=['INDEPENDENT_D5_MAPPING_APPROVAL'],
        physical_xml_candidates={'T1RXXXXG5': '1'})
    return binding, dict(insured_identity='0012345678', last_name='Test', first_name='Double Name')


@pytest.mark.parametrize('employment,flag', [('external_secondary', '0'), ('internal_secondary', '1')])
@pytest.mark.parametrize('event', ['hire', 'transfer', 'termination'])
def test_d5_preserves_separate_name_columns_and_does_not_infer_transfer_dates(employment, flag, event):
    b, identity = d5(event)
    if event == 'hire':
        b['values']['workplace_created_on'] = '2026-08-15'
    rows, _ = _d5(b, identity, employment, FIRST)
    xml = rows[0]['physical_xml_candidates']
    assert xml['T1RXXXXG11'] == flag and xml['T1RXXXXG92S'] == 'Double Name'
    assert xml['T1RXXXXG8S'] == '0012345678' and xml['T1RXXXXG14S'] == '2419.2'
    assert ('T1RXXXXG101D' in xml) == (event == 'hire')
    assert ('T1RXXXXG102D' in xml) == (event == 'termination')
    if event == 'hire':
        assert xml['T1RXXXXG18D'] == '15082026'
    if event == 'transfer':
        assert 'D5_TRANSFER_DATES_REQUIRE_EXPLICIT_EVIDENCE' in rows[0]['unresolved_dependencies']
    assert 'INDEPENDENT_D5_MAPPING_APPROVAL' in rows[0]['unresolved_dependencies']


@pytest.mark.parametrize('defect', ['identity', 'name', 'workplace', 'event', 'category'])
def test_d5_identity_event_or_category_mismatch_rejected(defect):
    b, identity = d5()
    if defect == 'identity':
        identity['insured_identity'] = '1234567890'
    if defect == 'name':
        identity['last_name'] = 'Different'
    if defect == 'workplace':
        b['values']['workplace_created_on'] = '2026-09-02'
    if defect == 'event':
        b['native_event_projection']['candidate']['fields']['10']['end'] = '01092026'
    with pytest.raises(FormFieldError):
        _d5(b, identity, 'primary' if defect == 'category' else 'external_secondary', FIRST)


def d6():
    row = dict(employee_id=4, employment_contract_id=12, evidence_id=6, evidence_revision=1, interval_number=1,
        source_proof=dict(workflow_sha256='9' * 64, live_hr_binding_sha256='5' * 64),
        values=dict(insured_identity='0012345678', first_name='Test', start_day=5, end_day=8, service_days=4,
                    normal_days=30, special_service_code='ЗПЗ013А1'))
    native = dict(company_id=1, payroll_period_id=8, source_coverage='COMPLETE', applicability='APPLICABLE',
        statutory_mapping_approved=False, official_generation='BLOCKED', rows=[row], workflow_sha256='9' * 64)
    native['projection_sha256'] = digest(native)
    bound = deepcopy(row)
    bound['values']['citizenship'] = 0
    bound.update(personnel_binding={}, missing_required_fields=[], unresolved_dependencies=['D6_BASIS_CODE_NORMATIVE_MAPPING'],
                 physical_xml_candidates={'T1RXXXXG5': '0'})
    return dict(company_id=1, payroll_period_id=8, native_projection=native, rows=[bound],
                native_projection_sha256=native['projection_sha256'], source_coverage='COMPLETE', applicability='APPLICABLE')


def test_d6_documented_row_runs_existing_full_contract_and_preserves_pending_approval():
    rows, _ = _d6(d6(), FIRST)
    assert rows[0]['checks'] == 'FULL_ROW_CONTRACT_CHECKED'
    assert 'D6_BASIS_CODE_NORMATIVE_MAPPING' in rows[0]['unresolved_dependencies']
    assert rows[0]['physical_xml_candidates']['T1RXXXXG11'] == '4'


@pytest.mark.parametrize('defect', ['drift', 'missing', 'overlap', 'tamper', 'excess', 'duplicate'])
def test_d6_rejects_rehashed_bad_or_unrelated_interval(defect):
    b = d6()
    native = b['native_projection']
    if defect == 'drift':
        b['rows'][0]['employee_id'] += 1
    elif defect == 'tamper':
        b['rows'][0]['values']['service_days'] = 3
    elif defect == 'duplicate':
        b['rows'] *= 2
        native['rows'] *= 2
    else:
        for record in (b, native):
            if defect == 'missing':
                record['rows'][0]['source_proof']['live_hr_binding_sha256'] = None
            if defect == 'overlap':
                record['rows'][0]['values']['service_hours'] = 1
            if defect == 'excess':
                record['rows'][0]['values']['service_days'] = 5
    del native['projection_sha256']
    b['native_projection_sha256'] = native['projection_sha256'] = digest(native)
    with pytest.raises(FormFieldError):
        _d6(b, FIRST)


@pytest.mark.asyncio
@pytest.mark.parametrize('scope', [dict(kind='d1', employment_event_id=4), dict(kind='d5', payroll_period_id=1),
                                   dict(kind='d6', payroll_period_id=True), dict(kind='4df', payroll_period_id=2)])
async def test_scope_is_native_and_form_specific(scope):
    with pytest.raises(ValueError):
        await project_documented_personnel(None, company_id=88, **scope)

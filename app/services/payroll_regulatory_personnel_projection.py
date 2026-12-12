"""Read-only native personnel projections for internal D1, D5 and D6 review.

Public entry points accept a PostgreSQL scope, never caller-supplied row facts.
No official report, normative approval or signed snapshot is created here.
"""
from calendar import monthrange
from collections import defaultdict
from datetime import date
from decimal import Decimal as D

from sqlalchemy import select

from app.models.employee import Employee
from app.models.employment_contract import EmploymentContract
from app.models.payroll import PayrollCalculationLine as Line, PayrollPeriod
from app.services.payroll_regulatory_d1_completeness import money, strict_d1_completeness
from app.services.payroll_regulatory_d5_d6_workflow import digest, positive_id, valid_digest
from app.services.payroll_regulatory_form_fields import (
    CONTRACT_SHA256, FormFieldError, _date, _money, _normalize_row_cells, field_contract, map_review_row,
)
from app.services.payroll_regulatory_personnel_fact_binding import (
    bind_personnel_to_d1_sources, bind_personnel_to_d5_event, bind_personnel_to_d6_sources,
)
from app.services.payroll_regulatory_xsd_contract import FORMS, HASHES
from app.services.payroll_tax_policy_correction_source import canonical, source_hash


def _check(condition, reason):
    if not condition:
        raise FormFieldError(reason)


def _check_binding(binding, company, kind, scope):
    key = 'employment_event_id' if kind == 'd5' else 'payroll_period_id'
    _check(binding.get('schema') == kind.upper() + '_NATIVE_PERSONNEL_SOURCE_BINDINGS_V1'
           and binding.get('company_id') == company and binding.get(key) == scope
           and binding.get('statutory_mapping_approved') is False and binding.get('official_generation') == 'BLOCKED'
           and binding.get('source_sha256') == source_hash({k: v for k, v in binding.items() if k != 'source_sha256'}),
           'Native personnel scope, seal or approval state mismatch')


def _cells(kind, first, values, evidence, *, unresolved, retained_xml):
    _check(first.day == 1 and first >= date(2026, 7, 1), 'Version 11 requires a reporting month from July 2026')
    xml, dependencies, missing = _normalize_row_cells(
        kind, values, days=monthrange(first.year, first.month)[1], partial=True)
    fields = {f['key']: f['xml_tag'] for f in field_contract(kind)['fields'] if f['section'] == 'rows'}
    dependencies.update(unresolved)
    # No partial D1 approval or numeric sex-code inference from the paper value.
    if kind == 'd1':
        xml.pop(fields['gender'], None)
    _check(all(xml.get(tag) == value for tag, value in retained_xml.items()),
           'Native physical candidates changed during personnel projection')
    checks = 'PARTIAL_CELLS_ONLY'
    if kind == 'd6' and not missing:
        full = map_review_row(kind, values, reporting_month=first.isoformat()[:7])
        _check(full['xml_fields'] == xml and full['statutory_mapping_approved'] is False
               and full['official_generation'] == 'BLOCKED', 'D6 complete-row physical contract differs')
        dependencies.update(full['unresolved_dependencies'])
        checks = 'FULL_ROW_CONTRACT_CHECKED'
    return dict(values=values, physical_xml_candidates=xml, missing_required_fields=sorted(missing),
                physical_fields_without_candidate=sorted(k for k, tag in fields.items() if tag not in xml),
                unresolved_dependencies=sorted(dependencies), source_proof=evidence, checks=checks)


async def _employee(db, company, employee_id, contract_id):
    # Read separate name columns. A free-text name is never split by whitespace.
    row = (await db.execute(select(
        Employee.tax_number.label('insured_identity'), Employee.first_name, Employee.last_name, Employee.middle_name,
        EmploymentContract.employment_kind, EmploymentContract.work_arrangement,
    ).select_from(EmploymentContract).join(Employee,
        (Employee.company_id == EmploymentContract.company_id) & (Employee.id == EmploymentContract.employee_id)
    ).where(EmploymentContract.company_id == company, EmploymentContract.id == contract_id,
            Employee.id == employee_id))).mappings().one_or_none()
    _check(row is not None, 'Wrong company, contract or employee for native personnel projection')
    identity = {k: row[k] for k in ('insured_identity', 'first_name', 'last_name', 'middle_name') if row[k] is not None}
    return identity, row['employment_kind'], row['work_arrangement']


def _d1_index(binding):
    financial, dated = binding['native_financial_review'], binding['native_dated_review']
    complete = strict_d1_completeness(dated)
    for review in (financial, dated):
        _check(review['company_id'] == binding['company_id']
               and review['payroll_period_id'] == binding['payroll_period_id']
               and review['report_kind'] == 'd1' and review['review_only'] is True
               and review['official_statutory_generation'] == 'BLOCKED', 'D1 native company or month changed')
    _check(financial['approved_normative_mapping'] is False and not complete['missing_source_line_ids'],
           'D1 requires complete dated USC evidence and unapproved mapping')
    controls = {r['statutory_line_id']: r for r in dated['dated_controls']}
    index, used = {}, set()
    for person in binding['rows']:
        ident = positive_id(person['payroll_calculation_id'], 'D1 calculation')
        _check(ident not in index, 'Duplicate personnel calculation')
        index[ident] = person
    result = []
    for row in financial['rows']:
        calc = row['payroll_calculation_id']
        person = index.pop(calc, None)
        _check(person is not None and row['employee_id'] == person['employee_id']
               and row['employment_contract_id'] == person['employment_contract_id']
               and row['company_id'] == binding['company_id'] and row['payroll_period_id'] == binding['payroll_period_id']
               and row['review_only'] is True and row['currency_code'] == 'UAH', 'D1 personnel membership mismatch')
        lines = []
        for line in row['usc_evidence']:
            line_id = line['statutory_line_id']
            control = controls.get(line_id)
            _check(line_id not in used and control is not None and control['payroll_calculation_id'] == calc
                   and line['currency_code'] == 'UAH' and money(line['base_amount']) >= 0
                   and money(control['statutory_contribution_amount']) == money(line['amount']),
                   'D1 financial and dated USC membership or amount mismatch')
            lines.append(control)
            used.add(line_id)
        _check(lines and sum(money(x['amount']) for x in row['usc_evidence']) == money(row['employer_contribution_amount']),
               'D1 employee USC amount mismatch')
        result.append((row, person, lines))
    _check(not index and used == set(controls) and len(result) == financial['source_count']
           and len(result) == complete['calculation_count']
           and sum(money(r['gross_amount']) for r, _, _ in result) == money(financial['gross_total'])
           and money(financial['employer_contribution_total']) == money(complete['employer_contribution_total']),
           'D1 incomplete coverage or inconsistent financial totals')
    return result, complete


def _salary_cells(row, controls, earnings, first):
    """Emit financial cells only for a single, fully attributable salary base.

    Dated source amounts, payroll gross, assessed base and USC are independent
    controls. Mixed income or adjusted bases stay in the review ledger.
    """
    sources = [s for c in controls for s in c['dated_sources']]
    months = {_date(s[key], key).replace(day=1) for s in sources
              for key in ('income_effective_from', 'income_effective_to')}
    if months != {first}:
        return {}, ['D1_EXPLICIT_INCOME_PERIOD_ALLOCATION_REQUIRED']
    if (len(controls) != 1 or len(row['usc_evidence']) != 1 or not earnings
            or any(e['line_type'] != 'salary' or not e['source_salary_rate_id'] for e in earnings)):
        return {}, ['D1_EXPLICIT_INCOME_CATEGORY_ALLOCATION_REQUIRED']
    inventory = {line['id']: line for line in earnings}
    attributed = defaultdict(D)
    for source in sources:
        identifier = source['payroll_calculation_line_id']
        line = inventory.get(identifier)
        _check(line is not None and line['payroll_calculation_id'] == row['payroll_calculation_id']
               and line['currency_code'] == 'UAH', 'D1 dated source refers to unrelated earnings')
        if (line['source_effective_from'] != source['income_effective_from']
                or line['source_effective_to'] != source['income_effective_to']):
            return {}, ['D1_EXPLICIT_INCOME_PERIOD_ALLOCATION_REQUIRED']
        attributed[identifier] += money(source['source_amount'])
    gross = money(row['gross_amount'])
    _check(len(inventory) == len(earnings) and sum(money(e['amount']) for e in earnings) == gross,
           'D1 payroll gross differs from the native salary lines')
    if set(attributed) != set(inventory) or any(money(inventory[k]['amount']) != v for k, v in attributed.items()):
        return {}, ['D1_EXPLICIT_INCOME_CATEGORY_ALLOCATION_REQUIRED']
    base = money(row['usc_evidence'][0]['base_amount'])
    if base != gross:
        return {}, ['D1_BASE_CAP_MINIMUM_AND_CATEGORY_RECONCILIATION']
    return dict(income_month=first.month, income_year=first.year, gross_accrued=_money(gross, 'gross'),
                usc_base=_money(base, 'usc_base'), usc_accrued=_money(row['employer_contribution_amount'], 'usc')), []


async def _d1(db, binding, first):
    index, complete = _d1_index(binding)
    ids = [row['payroll_calculation_id'] for row, _, _ in index]
    earnings = defaultdict(list)
    records = (await db.execute(select(
        Line.id, Line.payroll_calculation_id, Line.currency_code, Line.line_type, Line.amount, Line.source_salary_rate_id,
        Line.source_effective_from, Line.source_effective_to,
    ).where(Line.company_id == binding['company_id'], Line.payroll_calculation_id.in_(ids)).order_by(Line.id))).mappings()
    for entry in records:
        earnings[entry['payroll_calculation_id']].append(canonical(dict(entry)))
    rows = []
    for row, person, controls in index:
        identity, kind, arrangement = await _employee(
            db, binding['company_id'], row['employee_id'], row['employment_contract_id'])
        calc = row['payroll_calculation_id']
        cells, issues = _salary_cells(row, controls, earnings[calc], first)
        if kind in {'primary', 'internal_secondary', 'external_secondary'}:
            cells['primary_employment'] = int(kind == 'primary')
        if arrangement in {'full_time', 'part_time'}:
            cells['part_time'] = int(arrangement == 'part_time')
        proof = dict(payroll_calculation_id=calc, calculation_revision=row['calculation_revision'],
                     employee_id=row['employee_id'], employment_contract_id=row['employment_contract_id'],
                     statutory_line_ids=[c['statutory_line_id'] for c in controls],
                     dated_source_ids=[s['source_id'] for c in controls for s in c['dated_sources']],
                     earning_line_ids=[e['id'] for e in earnings[calc]], earnings_sha256=source_hash(earnings[calc]),
                     personnel_sha256=source_hash(person['personnel_binding']),
                     employee_contract_candidate_sha256=source_hash([identity, kind, arrangement]))
        rows.append(_cells('d1', first, person['values'] | identity | cells, proof,
            unresolved=binding['unresolved_dependencies'] + issues + ['D1_HISTORICAL_CONTRACT_STATUS_REVIEW',
                'D1_BASE_CAP_MINIMUM_AND_CATEGORY_RECONCILIATION'], retained_xml=person['physical_xml_candidates']))
    return rows, dict(native_coverage=complete, native_gross_total=binding['native_financial_review']['gross_total'],
                      native_usc_total=binding['native_financial_review']['employer_contribution_total'],
                      calculations_without_monetary_candidate=[row['source_proof']['payroll_calculation_id']
                          for row in rows if 'usc_accrued' not in row['values']])


def _d5(binding, identity, employment_kind, first):
    native = binding['native_event_projection']
    candidate = native['candidate']
    event, fields = candidate['identity'], candidate['fields']
    _check(native['source_binding'] == 'PERSISTED_POSTGRESQL_RECORDS_VERIFIED'
           and native['statutory_field_mapping_approved'] is False and native['official_generation'] == 'BLOCKED'
           and candidate['official_row'] is False and candidate['normative_mapping'] == 'NOT_APPROVED'
           and event['company_id'] == binding['company_id'] and event['employment_event_id'] == binding['employment_event_id']
           and event['source_sha256'] == native['persisted_erp_evidence_sha256']
           and candidate['candidate_sha256'] == digest(dict(identity=event, fields=fields)), 'D5 event evidence mismatch')
    name = ' '.join(identity[k].strip() for k in ('last_name', 'first_name', 'middle_name') if identity.get(k))
    _check(identity.get('insured_identity') == fields['08'] and fields['09'] == name,
           'D5 separate identity fields differ from the persisted event candidate')
    day = _date(event['effective_date'], 'event')
    event_kind = event['event_kind']
    start = day.strftime('%d%m%Y') if event_kind == 'hire' else None
    end = day.strftime('%d%m%Y') if event_kind == 'termination' else None
    _check(day.replace(day=1) == first and event_kind in {'hire', 'termination', 'transfer'}
           and fields['10'] == {'start': start, 'end': end} and fields['12'] == int(event_kind == 'transfer'),
           'D5 event direction or month mismatch')
    values = binding['values'] | identity
    for column, key in [('07', 'person_category'), ('12', 'transfer'), ('13', 'professional_name'),
                        ('14', 'profession_code'), ('15', 'position_name'), ('16', 'event_document'),
                        ('17', 'termination_ground')]:
        if fields[column] is not None:
            values[key] = fields[column]
    if start:
        values['event_start'] = day.isoformat()
    if end:
        _check(bool(fields['17']), 'D5 termination requires an actual legal ground')
        values['event_end'] = day.isoformat()
    if fields['07'] == 2:
        _check(employment_kind in {'internal_secondary', 'external_secondary'}, 'D5 secondary employment mismatch')
        values['internal_secondary'] = int(employment_kind == 'internal_secondary')
    else:
        _check(fields['07'] == 1 and employment_kind == 'primary', 'D5 employment category mismatch')
    created = values.get('workplace_created_on')
    _check(not created or _date(created, 'workplace_created_on') <= day, 'D5 workplace postdates event')
    _check(fields['18'] is None or (created and fields['18'] == _date(created, 'workplace_created_on').strftime('%d%m%Y')),
           'D5 conflicting workplace creation evidence')
    issues = binding['unresolved_dependencies'] + ['D5_EXECUTED_ORDER_DETAILS_REVIEW']
    if not start and not end:
        issues.append('D5_TRANSFER_DATES_REQUIRE_EXPLICIT_EVIDENCE')
    proof = dict(employee_id=event['employee_id'], employment_contract_id=event['contract_id'],
        employment_event_id=event['employment_event_id'], native_event_sha256=event['source_sha256'],
        professional_evidence_id=native['professional_evidence_id'], candidate_sha256=candidate['candidate_sha256'],
        personnel_sha256=source_hash(binding['personnel_binding']))
    return [_cells('d5', first, values, proof, unresolved=issues,
                   retained_xml=binding['physical_xml_candidates'])], dict(scope='ONE_PERSISTED_EVENT')


def _d6(binding, first):
    native = binding['native_projection']
    _check(binding['source_coverage'] == 'COMPLETE' and native['source_coverage'] == 'COMPLETE'
           and native['projection_sha256'] == binding['native_projection_sha256']
           and native['projection_sha256'] == digest({k: v for k, v in native.items() if k != 'projection_sha256'})
           and native['official_generation'] == 'BLOCKED' and native['statutory_mapping_approved'] is False
           and native['company_id'] == binding['company_id'] and native['payroll_period_id'] == binding['payroll_period_id']
           and native['applicability'] == binding['applicability'] and len(native['rows']) == len(binding['rows']),
           'D6 coverage, scope or native projection mismatch')
    seen, rows = set(), []
    for source, row in zip(native['rows'], binding['rows'], strict=True):
        key = (row['evidence_id'], row['interval_number'])
        ids = ('employee_id', 'employment_contract_id', 'evidence_id', 'evidence_revision', 'interval_number')
        _check(key not in seen and all(source[k] == row[k] for k in ids)
               and source['source_proof'] == row['source_proof']
               and source['values'] == {k: v for k, v in row['values'].items() if k != 'citizenship'}
               and row['source_proof']['workflow_sha256'] == native['workflow_sha256'],
               'D6 employee or interval source mismatch')
        seen.add(key)
        if row['values'].get('special_service_code'):
            _check(valid_digest(row['source_proof']['live_hr_binding_sha256']), 'D6 live HR binding required')
        proof = dict(row['source_proof'], **{k: row[k] for k in ids},
                     personnel_sha256=source_hash(row['personnel_binding']))
        result = _cells('d6', first, row['values'], proof, unresolved=row['unresolved_dependencies'],
                        retained_xml=row['physical_xml_candidates'])
        _check(result['missing_required_fields'] == sorted(row['missing_required_fields']),
               'D6 missing fields disagree with native coverage')
        rows.append(result)
    _check(rows or native['status'] == 'REVIEWED_NOT_APPLICABLE', 'D6 empty applicability not reviewed')
    return rows, dict(source_coverage=binding['source_coverage'], applicability=binding['applicability'],
                      native_projection_sha256=native['projection_sha256'], workflow_sha256=native['workflow_sha256'])


async def project_documented_personnel(db, *, company_id, kind, payroll_period_id=None, employment_event_id=None):
    """Resolve a payroll month (D1/D6) or one active HR event (D5)."""
    positive_id(company_id, 'company')
    _check(kind in ('d1', 'd5', 'd6') and ((kind == 'd5' and payroll_period_id is None)
           or (kind != 'd5' and employment_event_id is None)), 'Wrong personnel projection scope')
    scope = positive_id(employment_event_id if kind == 'd5' else payroll_period_id, 'native personnel scope')
    _check(not (db.new or db.dirty or db.deleted), 'A clean read-only personnel review session is required')
    if kind == 'd5':
        binding = await bind_personnel_to_d5_event(db, company_id=company_id, employment_event_id=scope)
        _check_binding(binding, company_id, kind, scope)
        event = binding['native_event_projection']['candidate']['identity']
        first = _date(event['effective_date'], 'event').replace(day=1)
        identity, employment, _ = await _employee(db, company_id, event['employee_id'], event['contract_id'])
        rows, control = _d5(binding, identity, employment, first)
    else:
        month = (await db.execute(select(PayrollPeriod.year, PayrollPeriod.month,
            PayrollPeriod.start_date, PayrollPeriod.end_date).where(
            PayrollPeriod.company_id == company_id, PayrollPeriod.id == scope))).one_or_none()
        _check(month is not None, 'Native payroll period not found')
        first = date(month.year, month.month, 1)
        _check(first >= date(2026, 7, 1) and first == month.start_date and
               month.end_date == first.replace(day=monthrange(first.year, first.month)[1]),
               'A complete version 11 payroll month is required')
        loader = bind_personnel_to_d1_sources if kind == 'd1' else bind_personnel_to_d6_sources
        binding = await loader(db, company_id=company_id, payroll_period_id=scope)
        _check_binding(binding, company_id, kind, scope)
        rows, control = await _d1(db, binding, first) if kind == 'd1' else _d6(binding, first)
    body = canonical(dict(schema='payroll-personnel-physical-candidates-v1', kind=kind,
        form_code=FORMS[kind], reporting_month=first.isoformat()[:7], field_contract_sha256=CONTRACT_SHA256,
        schema_sha256=HASHES[FORMS[kind]], common_types_sha256=HASHES['common_types'], company_id=company_id,
        payroll_period_id=payroll_period_id, employment_event_id=employment_event_id,
        native_binding_sha256=binding['source_sha256'], rows=rows, controls=control, review_only=True,
        status='INTERNAL_CANDIDATES' if rows else 'REVIEWED_NOT_APPLICABLE',
        statutory_mapping_approved=False, official_generation='BLOCKED', official_rows_generated=0))
    return dict(body, packet_sha256=digest(body))


async def verify_documented_personnel(db, *, packet, **scope):
    """An unkeyed digest alone cannot authenticate a submitted packet."""
    _check(type(packet) is dict and valid_digest(packet.get('packet_sha256'))
           and packet.get('packet_sha256') == digest({k: v for k, v in packet.items() if k != 'packet_sha256'}),
           'Personnel packet integrity mismatch')
    current = await project_documented_personnel(db, **scope)
    _check(digest(current) == digest(packet), 'Personnel packet differs from the current native evidence')
    return True

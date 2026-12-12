"""Read existing payroll and HR snapshots and reconcile current personnel facts.

A saved source is not proof that subsequently reviewed personnel facts were
present when it was saved. Keep those two parts of the witness separate.
"""
from sqlalchemy import select, text

from app.models.employment_contract import EmploymentContract
from app.models.payroll import PayrollCalculation
from app.models.payroll_regulatory_report import PayrollRegulatoryReport as Report, PayrollRegulatoryReportRow as Row
from app.services.payroll_regulatory_aggregate_snapshot_store import prepare_aggregate
from app.services.payroll_regulatory_correction_projection import review_and_seal_persisted_correction
from app.services.payroll_regulatory_correction_snapshot_store import validate_snapshot_envelope
from app.services.payroll_regulatory_d1_completeness import money
from app.services.payroll_regulatory_d5_d6_workflow import build_verified_d5_d6_workflow, digest, positive_id
from app.services.payroll_regulatory_hr_snapshot_store import load_hr_snapshot
from app.services.payroll_regulatory_persisted_source_verifier import verify_persisted_payroll_sources
from app.services.payroll_regulatory_personnel_projection import project_documented_personnel
from app.services.payroll_regulatory_readiness_service import payroll_regulatory_readiness
from app.services.payroll_regulatory_revision_chain_review import review_persisted_revision_chain
from app.services.payroll_regulatory_source_snapshot_service import prepare_source_snapshot


class PersonnelSnapshotError(ValueError):
    pass


def _require(condition, reason):
    if not condition:
        raise PersonnelSnapshotError(reason)


def _check_rows(saved, expected, packet):
    _require(len(saved) == len(expected) == len(packet['rows']) and saved,
             'D1 saved and current membership differ')
    current = {}
    for number, (row, candidate) in enumerate(zip(saved, expected, strict=True), 1):
        _require(row.row_no == number and all(getattr(row, k) == v for k, v in candidate.items()),
                 'D1 saved row differs from the native financial source')
        calc = row.payroll_calculation_id
        _require(calc not in current, 'Duplicated saved D1 calculation')
        current[calc] = (row.employee_id, row.employment_contract_id)
    for row in packet['rows']:
        source = row['source_proof']
        _require(current.pop(source['payroll_calculation_id'], None) ==
                 (source['employee_id'], source['employment_contract_id']),
                 'D1 personnel row differs from the saved employee or contract')
    _require(not current, 'Missing personnel row for saved D1 source')


def _check_correction(stored, params):
    _require(stored is not None, 'Retained D1 correction snapshot not found')
    _require(all(stored[key] == value for key, value in params.items() if key != 'projection_json')
             and digest(stored['projection']) == params['projection_sha256'],
             'Retained correction differs from the native revision chain')


async def _d1_correction(db, snapshot_id, scope, packet):
    result = await review_and_seal_persisted_correction(db, **scope, report_kind='d1')
    _require(result.get('status') == 'INTERNAL_FINANCIAL_PROJECTION_VERIFIED'
             and result.get('official_generation') == 'BLOCKED', 'Unverified D1 financial correction')
    seal = result['seal']
    source = seal['payload']
    active = sorted(row['source_proof']['payroll_calculation_id'] for row in packet['rows'])
    amounts = [line['replacement_tax'] for line in source['components']
               if line['component'] == 'unified_social_contribution']
    _require(active == source['active_calculation_ids'] and len(amounts) == 1
             and money(amounts[0]) == money(packet['controls']['native_usc_total']),
             'D1 active payroll or USC differs from the correction')
    if len(active) > 1:
        chain = await review_persisted_revision_chain(db, **scope)
        inventory = (await db.execute(select(
            PayrollCalculation.id, PayrollCalculation.company_id, PayrollCalculation.payroll_period_id,
            PayrollCalculation.employment_contract_id, EmploymentContract.employee_id, PayrollCalculation.revision,
        ).join(EmploymentContract, (EmploymentContract.id == PayrollCalculation.employment_contract_id)
            & (EmploymentContract.company_id == PayrollCalculation.company_id)).where(
                PayrollCalculation.company_id == scope['company_id'],
                PayrollCalculation.payroll_period_id == scope['payroll_period_id']))).mappings().all()
        expected = prepare_aggregate(seal, chain, inventory, **scope, report_kind='d1')
        query = text("""SELECT company_id, payroll_period_id, report_kind, scope_sha256, schema_version,
                         projection, projection_sha256 FROM public.payroll_regulatory_aggregate_snapshots
                         WHERE company_id=:company_id AND payroll_period_id=:payroll_period_id
                           AND report_kind='d1' AND id=:id""")
    else:
        expected = validate_snapshot_envelope(**scope, report_kind='d1', sealed=seal)
        query = text("""SELECT company_id, payroll_period_id, report_kind, original_calculation_id,
                         replacement_calculation_id, schema_version, projection, projection_sha256
                         FROM public.payroll_regulatory_correction_snapshots
                         WHERE company_id=:company_id AND payroll_period_id=:payroll_period_id
                           AND report_kind='d1' AND id=:id""")
    stored = (await db.execute(query, dict(scope, id=snapshot_id))).mappings().one_or_none()
    _check_correction(stored, expected)
    return dict(snapshot_id=snapshot_id, schema=stored['schema_version'], sha256=stored['projection_sha256'])


async def _d1(db, report, scope, correction_id):
    readiness = await payroll_regulatory_readiness(db, **scope, report_kind='d1')
    await verify_persisted_payroll_sources(db, **scope, readiness=readiness)
    prepared = prepare_source_snapshot(readiness, report=report)
    saved = list((await db.scalars(select(Row).where(Row.company_id == report.company_id,
        Row.payroll_regulatory_report_id == report.id).order_by(Row.row_no)
        .execution_options(populate_existing=True))).all())
    packet = await project_documented_personnel(db, **scope, kind='d1')
    _check_rows(saved, prepared, packet)
    revised = any(row['source_proof']['calculation_revision'] > 1 for row in packet['rows'])
    _require(revised == (correction_id is not None), 'D1 corrected payroll requires its retained correction snapshot')
    correction = await _d1_correction(db, correction_id, scope, packet) if revised else None
    return dict(row_ids=[row.id for row in saved], checked_rows_sha256=digest(prepared),
                correction=correction), [packet]


def _event_ids(review):
    snapshot = review['snapshot']
    _require('employment_events' not in snapshot['missing_source_tables'], 'D5 employment event inventory missing')
    events = [row for row in snapshot['records'] if row['source_table'] == 'employment_events']
    ids = sorted(positive_id(event['source_id'], 'event') for event in events)
    _require(ids and len(ids) == len(set(ids)) and all(row['evidence_state'] == 'DATED' for row in events),
             'D5 requires unique active dated events. No implicit empty declaration')
    return ids


async def _hr(db, report, scope):
    ident = (await db.execute(text("""SELECT id FROM payroll_hr_review_snapshots
        WHERE company_id=:company_id AND payroll_period_id=:payroll_period_id
        AND report_kind=:kind AND payroll_regulatory_report_id=:report AND report_revision=:revision"""),
        dict(scope, kind=report.report_kind, report=report.id, revision=report.revision))).scalar_one_or_none()
    _require(ident is not None, 'No saved HR review for this report revision')
    retained = await load_hr_snapshot(db, company_id=report.company_id, snapshot_id=ident)
    review = retained['payload']['review']
    current = await build_verified_d5_d6_workflow(db, **scope)
    _require(digest(review) == digest(current), 'Saved HR inventory differs from the active native evidence')
    if report.report_kind == 'd6':
        packet = await project_documented_personnel(db, **scope, kind='d6')
        _require(packet['controls']['workflow_sha256'] == review['snapshot_sha256'],
                 'D6 personnel intervals refer to a different HR review')
        packets = [packet]
    else:
        packets = []
        for event_id in _event_ids(review):
            packet = await project_documented_personnel(
                db, company_id=report.company_id, kind='d5', employment_event_id=event_id)
            _require(packet['reporting_month'] == review['snapshot']['period_start'][:7]
                     and packet['rows'][0]['source_proof']['employment_event_id'] == event_id,
                     'D5 event outside the saved HR month')
            packets.append(packet)
    return dict(snapshot_id=ident, sha256=retained['sha256'], workflow_sha256=review['snapshot_sha256']), packets


async def reconcile_saved_personnel(db, *, company_id, payroll_period_id, report_id, kind, correction_snapshot_id=None):
    """No inserts, commits, permission changes or substitution of current personnel for historic evidence."""
    scope = dict(company_id=positive_id(company_id, 'company'), payroll_period_id=positive_id(payroll_period_id, 'period'))
    positive_id(report_id, 'report')
    if correction_snapshot_id is not None:
        positive_id(correction_snapshot_id, 'correction')
    _require(kind in ('d1', 'd5', 'd6') and (kind == 'd1' or correction_snapshot_id is None),
             'Unexpected personnel snapshot kind')
    _require(not (db.new or db.dirty or db.deleted), 'Clean personnel review session required')
    report = await db.scalar(select(Report).where(
        Report.company_id == company_id, Report.payroll_period_id == payroll_period_id,
        Report.id == report_id, Report.report_kind == kind).execution_options(populate_existing=True))
    _require(report is not None and report.status == 'draft', 'Draft report for the exact company and month required')
    saved, packets = (await _d1(db, report, scope, correction_snapshot_id) if kind == 'd1'
                      else await _hr(db, report, scope))
    body = dict(schema='payroll-personnel-source-comparison-v1', **scope, report_id=report_id,
        report_revision=report.revision, kind=kind, retained_source=saved, current_personnel_packets=packets,
        historical_personnel_projection_verified=False, comparison_persisted=False, review_only=True,
        official_generation='BLOCKED', statutory_mapping_approved=False, official_rows_generated=0)
    return dict(body, comparison_sha256=digest(body))


async def verify_saved_personnel(db, *, comparison, **scope):
    current = await reconcile_saved_personnel(db, **scope)
    _require(type(comparison) is dict and digest(current) == digest(comparison),
             'Personnel comparison differs from newly read records')
    return True

"""Append-only multi-contract financial evidence; never an official filing."""
import hashlib

from sqlalchemy import select, text

from app.models.payroll import PayrollCalculation
from app.models.employment_contract import EmploymentContract
from app.services.payroll_regulatory_revision_chain_review import review_persisted_revision_chain
from app.services.payroll_regulatory_correction_projection import canonical_bytes, verify_projection_seal, review_and_seal_persisted_correction
from app.services.payroll_mutation_guard import serialized_payroll_mutation
from app.services.payroll_regulatory_correction_snapshot_store import CorrectionSnapshotError

SCHEMA = 'payroll_internal_aggregate_correction_v1'


def digest(value):
    return hashlib.sha256(canonical_bytes(value)).hexdigest()


def prepare_aggregate(sealed, chain, calculations, *, company_id, payroll_period_id, report_kind):
    """Bind corrected predecessors and verified unchanged initial calculations."""
    if not verify_projection_seal(sealed):
        raise CorrectionSnapshotError('Invalid aggregate seal')
    source = sealed['payload']
    if (source.get('company_id') != company_id
            or source.get('payroll_period_id') != payroll_period_id
            or source.get('report_kind') != report_kind
            or report_kind not in ('d1', '4df')
            or source.get('source_provenance') != 'PERSISTED_POSTGRESQL'
            or source.get('official_generation') != 'BLOCKED'
            or source.get('official_form_fields_verified') is not False
            or source.get('schema') != 'payroll_internal_correction_projection_v2'
            or source.get('baseline_semantics') != 'immediate_predecessor'
            or chain.get('status') != 'REVISION_CHAIN_VERIFIED'
            or chain.get('data_origin') != 'PERSISTED_POSTGRESQL'
            or chain.get('company_id') != company_id
            or chain.get('payroll_period_id') != payroll_period_id
            or chain.get('official_generation') != 'BLOCKED'):
        raise CorrectionSnapshotError('Unverified aggregate scope')
    active = source.get('active_calculation_ids')
    history = source.get('excluded_historical_calculation_ids')
    if (not isinstance(active, list) or len(active) < 2
            or not isinstance(history, list)
            or any(type(i) is not int or i <= 0 for i in active + history)
            or len(set(active + history)) != len(active + history)
            or active != chain.get('active_calculation_ids')
            or history != chain.get('historical_calculation_ids')):
        raise CorrectionSnapshotError('Aggregate revision partition mismatch')
    by_id = {}
    for row in calculations:
        ident = row['id']
        if (ident in by_id or row['company_id'] != company_id
                or row['payroll_period_id'] != payroll_period_id):
            raise CorrectionSnapshotError('Aggregate calculation scope mismatch')
        by_id[ident] = row
    if set(by_id) != set(active + history):
        raise CorrectionSnapshotError('Incomplete aggregate calculation inventory')
    pairs = chain.get('immediate_predecessors', [])
    predecessors = {}
    for pair in pairs:
        original, replacement = pair['original_calculation_id'], pair['replacement_calculation_id']
        if (replacement in predecessors or original in predecessors.values()
                or original not in history or replacement not in active):
            raise CorrectionSnapshotError('Ambiguous aggregate predecessor')
        predecessors[replacement] = original
    unchanged = chain.get('unchanged_calculation_ids', [])
    if (not isinstance(unchanged, list)
            or any(type(i) is not int or i not in active for i in unchanged)
            or len(set(unchanged)) != len(unchanged)
            or set(unchanged) & set(predecessors)
            or sorted(unchanged) != source.get('unchanged_calculation_ids', [])):
        raise CorrectionSnapshotError('Invalid unchanged aggregate membership')
    if (set(predecessors) | set(unchanged) != set(active)
            or sorted(list(predecessors.values()) + unchanged) != source.get('baseline_calculation_ids')):
        raise CorrectionSnapshotError('Incomplete aggregate predecessor inventory')
    members = []
    contracts = set()
    covered = set()
    for replacement in active:
        original = predecessors.get(replacement, replacement)
        current, previous = by_id[replacement], by_id[original]
        contract = current['employment_contract_id']
        if (type(contract) is not int or contract <= 0 or contract in contracts
                or previous['employment_contract_id'] != contract
                or previous['employee_id'] != current['employee_id']
                or (replacement not in unchanged and previous['revision'] + 1 != current['revision'])
                or (replacement in unchanged and current['revision'] != 1)):
            raise CorrectionSnapshotError('Invalid aggregate contract transition')
        contracts.add(contract)
        historical = sorted(i for i in history if by_id[i]['employment_contract_id'] == contract)
        if replacement in unchanged and historical:
            raise CorrectionSnapshotError('Unchanged member has correction history')
        covered.update(historical)
        members.append(dict(employment_contract_id=contract, employee_id=current['employee_id'],
            original_calculation_id=original, replacement_calculation_id=replacement,
            historical_calculation_ids=historical, replacement_revision=current['revision']))
        if replacement in unchanged:
            members[-1]['membership_kind'] = 'unchanged'
    if covered != set(history):
        raise CorrectionSnapshotError('Unassigned aggregate history')
    members.sort(key=lambda row: row['employment_contract_id'])
    identity = dict(company_id=company_id, payroll_period_id=payroll_period_id,
                    report_kind=report_kind, members=members)
    payload = dict(schema=SCHEMA, **identity, financial_projection=source,
        financial_projection_sha256=sealed['digest'], source_provenance='PERSISTED_POSTGRESQL',
        approved_mappings=0, official_form_fields_verified=False, official_generation='BLOCKED')
    return dict(**{k: identity[k] for k in ('company_id', 'payroll_period_id', 'report_kind')},
        scope_sha256=digest(identity), projection_sha256=digest(payload),
        projection_json=canonical_bytes(payload).decode(), schema_version=SCHEMA)


@serialized_payroll_mutation(CorrectionSnapshotError)
async def persist_aggregate_correction_snapshot(db, *, company_id, payroll_period_id, report_kind):
    """Re-read financial provenance under the company lock; caller owns commit."""
    result = await review_and_seal_persisted_correction(
        db, company_id=company_id, payroll_period_id=payroll_period_id, report_kind=report_kind)
    if result.get('status') != 'INTERNAL_FINANCIAL_PROJECTION_VERIFIED':
        raise CorrectionSnapshotError('Aggregate financial projection is not verified')
    sealed = result['seal']
    chain = await review_persisted_revision_chain(db, company_id=company_id, payroll_period_id=payroll_period_id)
    calculations = (await db.execute(select(
        PayrollCalculation.id, PayrollCalculation.company_id, PayrollCalculation.payroll_period_id,
        PayrollCalculation.employment_contract_id, EmploymentContract.employee_id,
        PayrollCalculation.revision,
    ).join(EmploymentContract, (EmploymentContract.id == PayrollCalculation.employment_contract_id)
        & (EmploymentContract.company_id == PayrollCalculation.company_id)).where(PayrollCalculation.company_id == company_id,
            PayrollCalculation.payroll_period_id == payroll_period_id))).mappings().all()
    params = prepare_aggregate(sealed, chain, calculations, company_id=company_id,
                               payroll_period_id=payroll_period_id, report_kind=report_kind)
    new_id = (await db.execute(text('''
        INSERT INTO public.payroll_regulatory_aggregate_snapshots
            (company_id, payroll_period_id, report_kind, scope_sha256,
             schema_version, projection, projection_sha256)
        VALUES (:company_id, :payroll_period_id, :report_kind, :scope_sha256,
                :schema_version, CAST(:projection_json AS jsonb), :projection_sha256)
        ON CONFLICT ON CONSTRAINT uq_pras_scope DO NOTHING RETURNING id
    '''), params)).scalar_one_or_none()
    existing = (await db.execute(text('''
        SELECT id, projection, projection_sha256, schema_version
        FROM public.payroll_regulatory_aggregate_snapshots
        WHERE company_id=:company_id AND payroll_period_id=:payroll_period_id
          AND report_kind=:report_kind AND scope_sha256=:scope_sha256
    '''), params)).mappings().one()
    if (digest(existing['projection']) != params['projection_sha256']
            or existing['projection_sha256'] != params['projection_sha256']
            or existing['schema_version'] != SCHEMA):
        raise CorrectionSnapshotError('Conflicting immutable aggregate snapshot')
    return dict(status='PERSISTED_INTERNAL_SNAPSHOT_VERIFIED', id=existing['id'],
        created=new_id is not None, company_id=company_id, payroll_period_id=payroll_period_id,
        report_kind=report_kind, snapshot_kind='multi_contract', scope_sha256=params['scope_sha256'],
        projection_sha256=params['projection_sha256'], database_snapshot_persisted=True,
        owner_role_separation_verified=False, official_form_fields_verified=False,
        approved_mappings=0, official_generation='BLOCKED')

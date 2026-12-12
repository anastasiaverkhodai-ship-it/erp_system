"""Full migrated PSP cutover acceptance, wholly rolled back after each test.

All payroll identities and documentary fixtures are SYNTHETIC. Existing PSP
amounts are preservation witnesses, never legal approval of synthetic amounts.
This suite starts on the actual migrated disposable database, downgrades PSP
transactionally, executes exact retained d4cacd4 application code under the real
old SQL guards, then upgrades. It never disables guards, manufactures approval
rows, changes role grants, or commits the outer transaction. Run serially.
"""
from contextlib import ExitStack, contextmanager
from datetime import UTC, datetime
from decimal import Decimal as D
import ast
import hashlib
import importlib
import inspect
from importlib.machinery import SourceFileLoader
from importlib.util import module_from_spec, spec_from_loader
import json
from pathlib import Path
import sys
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from alembic.config import Config
from alembic.migration import MigrationContext
from alembic.operations import Operations
from alembic.script import ScriptDirectory
from sqlalchemy import MetaData, Table, text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine
from sqlalchemy.orm import registry
from sqlalchemy.pool import NullPool

from test_payroll_tax_policy_correction_migration_postgresql import (
    ROOT, _urls, _identity, _head, _acl, _schema as _tax_schema,
)
from test_payroll_tax_policy_corrections_postgresql import _setup, _request_data

pytestmark = [pytest.mark.asyncio, pytest.mark.skipif(
    __import__('os').getenv('RUN_POSTGRES_E2E') != '1', reason='Actual migrated isolated PostgreSQL required')]
BASE_REVISION = 'p13psp261208'
_config = Config(str(ROOT / 'alembic.ini'))
_config.set_main_option('script_location', str(ROOT / 'alembic'))
_SCRIPT = ScriptDirectory.from_config(_config)
REVISION = _SCRIPT.get_current_head()
TABLES = ('payroll_psp_documents', 'payroll_psp_claims', 'payroll_psp_claim_reviews',
          'payroll_psp_monthly_decisions', 'payroll_calculation_psp_bindings',
          'payroll_minimum_wage_correction_requests', 'payroll_minimum_wage_correction_reviews',
          'payroll_income_classification_requests', 'payroll_income_classification_reviews',
          'payroll_regulatory_artifacts', 'payroll_psp_recovery_evidence',
          'payroll_psp_recovery_cases', 'payroll_psp_recovery_reviews',
          'payroll_psp_recovery_events', 'payroll_psp_restoration_proofs',
          'payroll_employment_expansion_requests', 'payroll_employment_expansion_reviews',
          'payroll_personnel_reporting_facts', 'payroll_personnel_reporting_fact_reviews')
FIXTURES = Path(__file__).parent / 'fixtures' / 'psp_pre_cutover_d4cacd4'
HISTORICAL_COMMIT = 'd4cacd4671b388674b6b8b29392eab045754bc79'
SERVICES = ('payroll_statutory_service', 'payroll_dated_employee_statutory',
            'payroll_tax_policy_correction_source', 'payroll_tax_policy_correction_service',
            'payroll_deduction_payment_guard',
            'payroll_sick_settlement_service',
            'payroll_disbursement_service',
            'payroll_employee_balance_service',
            'payroll_paid_income_calculation',
            'payroll_paid_income_components',
            'payroll_paid_income_service')
HISTORY = (
    ('payroll_inputs', 'id'), ('payroll_input_salary_slices', 'id'),
    ('employee_salary_rates', 'id'), ('payroll_calculations', 'id'),
    ('payroll_calculation_lines', 'id'), ('payroll_statutory_results', 'id'),
    ('payroll_statutory_result_lines', 'id'), ('payroll_statutory_line_sources', 'id'),
    ('payroll_dated_statutory_seals', 'payroll_statutory_result_id'),
    ('payroll_employee_tax_profiles', 'id'), ('payroll_statutory_base_rules', 'id'),
    ('payroll_employee_tax_evidence', 'id'), ('payroll_statutory_rates', 'id'), ('payroll_disbursements', 'id'),
    ('journal_entries', 'id'), ('journal_entry_lines', 'id'), ('payroll_corrections', 'id'),
    ('payroll_tax_policy_correction_requests', 'id'), ('payroll_tax_policy_correction_reviews', 'id'),
    ('payroll_calculation_tax_policy_bindings', 'id'), ('payroll_sick_correction_applications', 'id'),
    ('payroll_sick_payroll_revisions', 'id'),
)


def _migration():
    # Exercise the entire current additive chain, including descendant guards.
    # Alembic's version marker stays unchanged: all DDL is transactionally undone.
    revisions = list(_SCRIPT.iterate_revisions(REVISION, 'p13taxpol261207'))
    assert revisions and revisions[-1].revision == BASE_REVISION
    assert all(row.down_revision == following.revision
               for row, following in zip(revisions, revisions[1:]))
    modules = [row.module for row in reversed(revisions)]
    assert modules[0].down_revision == 'p13taxpol261207'
    def upgrade():
        for module in modules:
            module.upgrade()
    def downgrade():
        for module in reversed(modules):
            module.downgrade()
    return SimpleNamespace(upgrade=upgrade, downgrade=downgrade)


async def _change(conn, operation):
    def run(sync):
        with Operations.context(MigrationContext.configure(sync)):
            operation()
    await conn.run_sync(run)


async def _schema(conn):
    result = await _tax_schema(conn)
    result['psp_functions'] = [tuple(row) for row in (await conn.execute(text("""
      SELECT p.proname,pg_get_function_identity_arguments(p.oid),pg_get_userbyid(p.proowner),
             p.prosecdef,p.proconfig,pg_get_functiondef(p.oid)
        FROM pg_proc p JOIN pg_namespace n ON n.oid=p.pronamespace
       WHERE n.nspname='public' AND (p.proname LIKE 'erp_psp_%' OR p.proname LIKE 'erp_min_wage_%' OR p.proname LIKE 'erp_income_classification_%'
         OR p.proname LIKE 'erp_regxml_%' OR p.proname LIKE 'erp_reginc_%' OR p.proname='erp_income_date_classification_consistency') ORDER BY 1,2
    """))).all()]
    result['all_erp_functions'] = [tuple(row) for row in (await conn.execute(text("""
      SELECT p.proname,pg_get_function_identity_arguments(p.oid),pg_get_userbyid(p.proowner),
             p.prosecdef,p.proconfig,pg_get_functiondef(p.oid)
        FROM pg_proc p JOIN pg_namespace n ON n.oid=p.pronamespace
       WHERE n.nspname='public' AND p.proname LIKE 'erp_%' ORDER BY 1,2
    """))).all()]
    return result


async def _pristine_psp(conn):
    # Never erase pre-existing data to make a cutover test appear empty.
    for table in TABLES:
        assert await conn.scalar(text(f'SELECT count(*) FROM public.{table}')) == 0, table
    assert await conn.scalar(text('SELECT count(*) FROM payroll_statutory_results WHERE NOT psp_legacy_accepted')) == 0
    assert await conn.scalar(text("SELECT count(*) FROM payroll_tax_policy_correction_requests WHERE source_snapshot->>'schema'='payroll-tax-policy-source-v2'")) == 0


async def _permissions(conn):
    assert await conn.scalar(text('SELECT current_user')) == 'erp_user'
    assert (await conn.execute(text('SELECT rolsuper,rolcreaterole,rolbypassrls FROM pg_roles WHERE rolname=current_user'))).one() == (False, False, False)
    assert not await conn.scalar(text("SELECT pg_has_role(current_user,'erp_snapshot_owner','MEMBER')"))
    for table in TABLES:
        qualified = 'public.' + table
        assert (await conn.execute(text("""
          SELECT has_table_privilege(current_user,:table,'SELECT'),has_table_privilege(current_user,:table,'INSERT'),
                 has_table_privilege(current_user,:table,'UPDATE'),has_table_privilege(current_user,:table,'DELETE'),
                 has_table_privilege(current_user,:table,'TRUNCATE'),has_table_privilege(current_user,:table,'REFERENCES'),
                 has_table_privilege(current_user,:table,'TRIGGER')
        """), {'table': qualified})).one() == (True, True, False, False, False, False, False)
        assert await conn.scalar(text('SELECT pg_get_userbyid(relowner) FROM pg_class WHERE oid=to_regclass(:table)'), {'table': qualified}) != 'erp_user'
        assert (await conn.execute(text("""
          SELECT has_sequence_privilege(current_user,:sequence,'USAGE'),
                 has_sequence_privilege(current_user,:sequence,'SELECT'),
                 has_sequence_privilege(current_user,:sequence,'UPDATE')
        """), {'sequence': qualified + '_id_seq'})).one() == (True, True, False)
        # Actual denied writes, not just catalog booleans. WHERE false cannot
        # alter any row if a privilege regression accidentally appears.
        for statement in (f'UPDATE {qualified} SET id=id WHERE false', f'DELETE FROM {qualified} WHERE false'):
            with pytest.raises(DBAPIError) as error:
                async with conn.begin_nested():
                    await conn.execute(text(statement))
            assert getattr(error.value.orig, 'sqlstate', None) == '42501'


async def _history(conn, company_id):
    result = {}
    for table, order in HISTORY:
        remove = "-'psp_legacy_accepted'" if table == 'payroll_statutory_results' else "-'source_psp_decision_id'" if table == 'payroll_statutory_result_lines' else ''
        # Both removed keys are absent in the old schema; PostgreSQL jsonb key
        # subtraction preserves every original column without ORM projection.
        scope = 'r.company_id=:company' if table != 'journal_entry_lines' else 'EXISTS (SELECT 1 FROM journal_entries j WHERE j.id=r.journal_entry_id AND j.company_id=:company)'
        result[table] = await conn.scalar(text(f"SELECT coalesce(jsonb_agg(to_jsonb(r){remove} ORDER BY r.{order}),'[]'::jsonb)::text FROM public.{table} r WHERE {scope}"), {'company': company_id})
    return result


def _check_sources():
    manifest = json.loads((FIXTURES / 'sha256.json').read_text())
    assert manifest['source_commit'] == HISTORICAL_COMMIT
    for name, expected in manifest['files'].items():
        assert hashlib.sha256((FIXTURES / name).read_bytes()).hexdigest() == expected


async def _old_mappers(conn):
    # Real reflected old tables, not current Table objects with columns hidden
    # by mock return values. No migration DDL or SQL guard is patched.
    metadata = MetaData()
    def reflect(sync):
        return [Table(name, metadata, autoload_with=sync, resolve_fks=True)
                for name in ('payroll_statutory_results', 'payroll_statutory_result_lines')]
    tables = await conn.run_sync(reflect)
    tree = ast.parse((FIXTURES / 'payroll_statutory.py.txt').read_text())
    for clsname, table in zip(('PayrollStatutoryResult', 'PayrollStatutoryResultLine'), tables):
        cls = next(node for node in tree.body if isinstance(node, ast.ClassDef) and node.name == clsname)
        names = {node.target.id for node in cls.body if isinstance(node, ast.AnnAssign)
                 and isinstance(node.target, ast.Name) and isinstance(node.value, ast.Call)
                 and isinstance(node.value.func, ast.Name) and node.value.func.id == 'mapped_column'}
        assert names == set(table.c.keys()), (clsname, names ^ set(table.c.keys()))
    mapper_registry = registry()
    result = type('ActualPrePSPResult', (), {})
    line = type('ActualPrePSPResultLine', (), {})
    mapper_registry.map_imperatively(result, tables[0])
    mapper_registry.map_imperatively(line, tables[1])
    return mapper_registry, result, line


@contextmanager
def _historical_python(result, line):
    """Use exact committed writers against actual old tables inside this test.

    This is test-only historical application selection. Runtime application,
    migration SQL, permissions and immutable data are never relaxed.
    """
    _check_sources()
    import app.services as package
    import app.models.payroll_statutory as models
    import test_payroll_tax_policy_corrections_postgresql as setup_module
    original_result, original_line = models.PayrollStatutoryResult, models.PayrollStatutoryResultLine
    saved = {name: importlib.import_module('app.services.' + name) for name in SERVICES}
    loaded = {}
    with ExitStack() as stack:
        # Include pre-bound helper imports, including private fixture aliases.
        for name, module in list(sys.modules.items()):
            if module is None or not name.startswith(('app.', 'test_payroll_')):
                continue
            for attribute, value in list(vars(module).items()):
                replacement = result if value is original_result else line if value is original_line else None
                if replacement is not None:
                    stack.enter_context(patch.object(module, attribute, replacement))
        try:
            for name in SERVICES:
                qualified = 'app.services.' + name
                loader = SourceFileLoader(qualified, str(FIXTURES / (name + '.py.txt')))
                spec = spec_from_loader(qualified, loader)
                module = module_from_spec(spec)
                sys.modules[qualified] = module
                setattr(package, name, module)
                loader.exec_module(module)
                loaded[name] = module
            # Financial writers must belong to this same historical application.
            # Current recovery writers legitimately query tables absent before
            # this cutover. Retain committed writers, never bypass SQL guards.
            historical_functions = {}
            for name, old_module in loaded.items():
                for attribute, current in vars(saved[name]).items():
                    retained = getattr(old_module, attribute, None)
                    if (inspect.isfunction(current) and current.__module__ == saved[name].__name__
                            and inspect.isfunction(retained)):
                        historical_functions[id(current)] = retained
            for name, module in list(sys.modules.items()):
                if module is None or not name.startswith(('app.', 'test_payroll_', 'tests.hr.')):
                    continue
                for attribute, value in list(vars(module).items()):
                    if id(value) in historical_functions:
                        stack.enter_context(patch.object(module, attribute, historical_functions[id(value)]))
            stack.enter_context(patch.object(setup_module, 'calculate_payroll_statutory_result', loaded[SERVICES[0]].calculate_payroll_statutory_result))
            stack.enter_context(patch.object(setup_module, 'request_tax_policy_correction', loaded[SERVICES[3]].request_tax_policy_correction))
            stack.enter_context(patch.object(setup_module, 'apply_tax_policy_correction', loaded[SERVICES[3]].apply_tax_policy_correction))
            yield loaded
        finally:
            for name, module in saved.items():
                sys.modules['app.services.' + name] = module
                setattr(package, name, module)
            replacements = {}
            for name, old_module in loaded.items():
                for attribute, value in vars(old_module).items():
                    replacement = getattr(saved[name], attribute, None)
                    if inspect.isfunction(value) and value.__module__ == old_module.__name__ and inspect.isfunction(replacement):
                        replacements[id(value)] = replacement
            # Helpers imported lazily during the old writer must not retain old
            # mapper or function aliases after the historical test context.
            for name, module in list(sys.modules.items()):
                if module is None or not name.startswith(('app.', 'test_payroll_')):
                    continue
                for attribute, value in list(vars(module).items()):
                    if value is result:
                        setattr(module, attribute, original_result)
                    elif value is line:
                        setattr(module, attribute, original_line)
                    elif id(value) in replacements:
                        setattr(module, attribute, replacements[id(value)])


async def _old_paid_v1_baseline(conn):
    mapper_registry, result, line = await _old_mappers(conn)
    try:
        with _historical_python(result, line) as old:
            async with AsyncSession(bind=conn, expire_on_commit=False, join_transaction_mode='create_savepoint') as db:
                # This old synthetic 1600/40000 benefit is a historical numeric
                # fixture only. We test preservation, never new legal approval.
                case = await _setup(db, initial_benefit=True, posted=True, paid_fraction=D(1))
                request_fn = old['payroll_tax_policy_correction_service'].request_tax_policy_correction
                apply_fn = old['payroll_tax_policy_correction_service'].apply_tax_policy_correction
                data = _request_data(case, key='SYNTHETIC-PRE-PSP-APPLIED', profiles=[dict(
                    employment_contract_id=case.contracts[0].id, category='standard',
                    supersedes_id=case.profiles[0].id, effective_from=case.period.start_date, effective_to=case.period.end_date)])
                request = await request_fn(db, company_id=case.company.id, data=data, actor_id=case.user.id)
                pending = await request_fn(db, company_id=case.company.id,
                    data=data.model_copy(update={'request_key': 'SYNTHETIC-PRE-PSP-PENDING'}), actor_id=case.user.id)
                assert request.source_snapshot['schema'] == pending.source_snapshot['schema'] == 'payroll-tax-policy-source-v1'
                app = await apply_fn(db, company_id=case.company.id, request_id=request.id, actor_id=case.reviewer.id)
                await db.flush()
                await db.execute(text('SET CONSTRAINTS ALL IMMEDIATE'))
                await db.execute(text('SET CONSTRAINTS ALL DEFERRED'))
                values = SimpleNamespace(company_id=case.company.id, creator_id=case.user.id,
                    reviewer_id=case.reviewer.id, employee_id=case.employee.id,
                    original_calculation_id=case.calculations[0].id, original_result_id=case.taxes[0].id,
                    applied_request_id=request.id, pending_request_id=pending.id, application_id=app.id,
                    replacement_calculation_id=app.payroll_calculation_ids[0],
                    original_net=case.taxes[0].net_amount)
                await db.commit()  # Releases this Session SAVEPOINT only.
                assert conn.in_transaction()
                return values
    finally:
        mapper_registry.dispose()


async def _blocked_downgrade(conn, migration):
    before_schema, before_acl = await _schema(conn), await _acl(conn)
    with pytest.raises(RuntimeError, match='Cannot discard PSP'):
        async with conn.begin_nested():
            await _change(conn, migration.downgrade)
    assert await _schema(conn) == before_schema
    assert await _acl(conn) == before_acl


async def test_empty_actual_psp_migration_roundtrip_preserves_all_guards_acl_and_head():
    runtime_url, owner_url = _urls()
    owner = create_async_engine(owner_url, poolclass=NullPool)
    runtime = create_async_engine(runtime_url, poolclass=NullPool)
    migration = _migration()
    config = Config(str(ROOT / 'alembic.ini'))
    config.set_main_option('script_location', str(ROOT / 'alembic'))
    assert ScriptDirectory.from_config(config).get_current_head() == REVISION
    try:
        async with runtime.connect() as conn:
            await _identity(conn, runtime_url.database, 'erp_user')
            await _permissions(conn)
        async with owner.connect() as conn:
            await _identity(conn, owner_url.database, 'anastasia')
            assert await _head(conn) == [REVISION]
            await _pristine_psp(conn)
            before_schema, before_acl = await _schema(conn), await _acl(conn)
            assert len(before_schema['psp_functions']) >= 48
            assert {'erp_psp_result_check', 'erp_psp_recalc_batch_complete',
                    'erp_min_wage_application_check'} <= {row[0] for row in before_schema['psp_functions']}
            await conn.rollback()
            outer = await conn.begin()
            try:
                await _change(conn, migration.downgrade)
                for table in TABLES:
                    assert await conn.scalar(text('SELECT to_regclass(:table)'), {'table': 'public.' + table}) is None
                assert not (await _schema(conn))['psp_functions']
                assert await conn.scalar(text("SELECT count(*) FROM information_schema.columns WHERE table_schema='public' AND column_name IN ('psp_legacy_accepted','source_psp_decision_id')")) == 0
                await _change(conn, migration.upgrade)
                assert await _schema(conn) == before_schema
                assert await _acl(conn) == before_acl
                assert await _head(conn) == [REVISION]
                await conn.execute(text('SET LOCAL ROLE erp_user'))
                await _permissions(conn)
                await conn.execute(text('RESET ROLE'))
            finally:
                await outer.rollback()
        async with owner.connect() as conn:
            assert await _schema(conn) == before_schema and await _acl(conn) == before_acl
            assert await _head(conn) == [REVISION]
    finally:
        await owner.dispose()
        await runtime.dispose()


async def test_actual_cutover_preserves_paid_history_v1_json_and_applied_idempotence():
    runtime_url, owner_url = _urls()
    owner = create_async_engine(owner_url, poolclass=NullPool)
    migration = _migration()
    try:
        async with owner.connect() as conn:
            await _identity(conn, owner_url.database, 'anastasia')
            await _pristine_psp(conn)
            before_schema, before_acl = await _schema(conn), await _acl(conn)
            assert await _head(conn) == [REVISION]
            await conn.rollback()
            outer = await conn.begin()
            try:
                await _change(conn, migration.downgrade)
                baseline = await _old_paid_v1_baseline(conn)
                before = await _history(conn, baseline.company_id)
                original_requests = await conn.scalar(text("SELECT jsonb_agg(to_jsonb(r) ORDER BY id)::text FROM payroll_tax_policy_correction_requests r WHERE company_id=:company"), {'company': baseline.company_id})
                assert await conn.scalar(text('SELECT sum(amount) FROM payroll_disbursements WHERE company_id=:company'), {'company': baseline.company_id}) == baseline.original_net
                assert await conn.scalar(text("SELECT count(*) FROM payroll_sick_correction_applications WHERE company_id=:company AND source_kind='tax_policy'"), {'company': baseline.company_id}) == 1
                await _change(conn, migration.upgrade)
                assert await _history(conn, baseline.company_id) == before
                await conn.execute(text('SELECT erp_tax_policy_source_check(r,false) FROM payroll_tax_policy_correction_requests r WHERE id=:request'), {'request': baseline.applied_request_id})
                assert await conn.scalar(text("SELECT column_default FROM information_schema.columns WHERE table_schema='public' AND table_name='payroll_statutory_results' AND column_name='psp_legacy_accepted'")) == 'false'
                assert await conn.scalar(text("SELECT bool_and(psp_legacy_accepted) FROM payroll_statutory_results WHERE company_id=:company"), {'company': baseline.company_id}) is True
                assert await conn.scalar(text('SELECT count(*) FROM payroll_statutory_result_lines WHERE company_id=:company AND source_psp_decision_id IS NOT NULL'), {'company': baseline.company_id}) == 0
                async with AsyncSession(bind=conn, expire_on_commit=False, join_transaction_mode='create_savepoint') as db:
                    from app.services.payroll_tax_policy_correction_service import apply_tax_policy_correction
                    from app.services.payroll_tax_policy_correction_source import TaxPolicyCorrectionError
                    from app.services.payroll_statutory_service import calculate_payroll_statutory_result
                    old = await calculate_payroll_statutory_result(db, company_id=baseline.company_id,
                        payroll_calculation_id=baseline.original_calculation_id, actor_user_id=baseline.creator_id)
                    assert old.id == baseline.original_result_id and old.net_amount == baseline.original_net and old.psp_legacy_accepted
                    app = await apply_tax_policy_correction(db, company_id=baseline.company_id,
                        request_id=baseline.applied_request_id, actor_id=baseline.reviewer_id)
                    assert app.id == baseline.application_id
                    with pytest.raises(TaxPolicyCorrectionError, match='new request and review with native PSP provenance'):
                        await apply_tax_policy_correction(db, company_id=baseline.company_id,
                            request_id=baseline.pending_request_id, actor_id=baseline.reviewer_id)
                    await db.commit()
                assert await _history(conn, baseline.company_id) == before
                assert await conn.scalar(text("SELECT jsonb_agg(to_jsonb(r) ORDER BY id)::text FROM payroll_tax_policy_correction_requests r WHERE company_id=:company"), {'company': baseline.company_id}) == original_requests
                # Actual new results must use default false, even on an old
                # income month; only physical pre-cutover rows received true.
                from test_payroll_psp_monthly_postgresql import seed_month, assess
                async with AsyncSession(bind=conn, expire_on_commit=False, join_transaction_mode='create_savepoint') as db:
                    fresh = await seed_month(db, claim=False)
                    result = await assess(db, fresh, fresh.calculations[0])
                    await db.flush()
                    assert result.psp_legacy_accepted is False
                    await db.execute(text('SET CONSTRAINTS ALL IMMEDIATE'))
                    await db.execute(text('SET CONSTRAINTS ALL DEFERRED'))
                    await db.commit()
                await _blocked_downgrade(conn, migration)
                assert await _history(conn, baseline.company_id) == before
            finally:
                await outer.rollback()
            assert await _schema(conn) == before_schema and await _acl(conn) == before_acl
            assert await _head(conn) == [REVISION]
    finally:
        await owner.dispose()


async def test_backdated_witness_and_new_v1_requests_denied_without_mutating_old_history():
    _, owner_url = _urls()
    owner = create_async_engine(owner_url, poolclass=NullPool)
    migration = _migration()
    try:
        async with owner.connect() as conn:
            await _identity(conn, owner_url.database, 'anastasia')
            await _pristine_psp(conn)
            await conn.rollback()
            outer = await conn.begin()
            try:
                await _change(conn, migration.downgrade)
                baseline = await _old_paid_v1_baseline(conn)
                await _change(conn, migration.upgrade)
                before = await _history(conn, baseline.company_id)
                for statement in (
                    'UPDATE payroll_statutory_results SET psp_legacy_accepted=false WHERE id=:result',
                    """INSERT INTO payroll_statutory_results (company_id,payroll_calculation_id,currency_code,gross_amount,
                       employee_withholding_amount,employer_contribution_amount,net_amount,calculated_by,calculated_at,psp_legacy_accepted)
                       SELECT company_id,payroll_calculation_id,currency_code,gross_amount,employee_withholding_amount,
                       employer_contribution_amount,net_amount,calculated_by,TIMESTAMPTZ '2001-01-01 00:00:00+00',true
                       FROM payroll_statutory_results WHERE id=:result""",
                ):
                    with pytest.raises(DBAPIError, match='database-owned') as error:
                        async with conn.begin_nested():
                            await conn.execute(text(statement), {'result': baseline.original_result_id})
                    assert getattr(error.value.orig, 'sqlstate', None) == '23514'
                from app.models.payroll_tax_policy_correction import PayrollTaxPolicyCorrectionRequest as Request
                async with AsyncSession(bind=conn, expire_on_commit=False, join_transaction_mode='create_savepoint') as db:
                    old = await db.get(Request, baseline.pending_request_id)
                    from app.services.payroll_tax_policy_correction_source import source_hash
                    payload = dict(old.payload, request_key='SYNTHETIC-FORGED-NEW-V1')
                    with pytest.raises(DBAPIError, match='source v2') as error:
                        async with db.begin_nested():
                            db.add(Request(company_id=old.company_id, employee_id=old.employee_id,
                                payroll_period_id=old.payroll_period_id, calculation_id=old.calculation_id,
                                request_key=payload['request_key'], fingerprint=source_hash(payload), payload=payload,
                                source_snapshot=old.source_snapshot, source_sha256=old.source_sha256,
                                parent_scope_id=old.parent_scope_id, created_by=baseline.creator_id,
                                created_at=datetime(2001, 1, 1, tzinfo=UTC)))
                            await db.flush()
                    assert getattr(error.value.orig, 'sqlstate', None) == '23514'
                    await db.commit()
                assert await _history(conn, baseline.company_id) == before
            finally:
                await outer.rollback()
    finally:
        await owner.dispose()


async def test_document_only_history_blocks_downgrade_before_any_financial_decision():
    _, owner_url = _urls()
    owner = create_async_engine(owner_url, poolclass=NullPool)
    migration = _migration()
    try:
        async with owner.connect() as conn:
            await _identity(conn, owner_url.database, 'anastasia')
            await _pristine_psp(conn)
            await conn.rollback()
            outer = await conn.begin()
            try:
                from test_payroll_psp_claims_postgresql import setup_case, doc
                async with AsyncSession(bind=conn, expire_on_commit=False, join_transaction_mode='create_savepoint') as db:
                    case = await setup_case(db)
                    evidence = await doc(db, case)
                    await db.commit()
                assert await conn.scalar(text('SELECT count(*) FROM payroll_psp_documents WHERE id=:id'), {'id': evidence.id}) == 1
                assert await conn.scalar(text('SELECT count(*) FROM payroll_psp_monthly_decisions')) == 0
                await _blocked_downgrade(conn, migration)
            finally:
                await outer.rollback()
    finally:
        await owner.dispose()

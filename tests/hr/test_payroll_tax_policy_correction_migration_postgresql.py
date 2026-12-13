"""Full migrated disposable-DB DDL and explicitly owner-role application proof.

The empty roundtrip uses transactional DDL and restores the original schema.
The application test creates only its own SYNTHETIC committed business history;
it is not represented as a runtime-role acceptance test.
"""
import importlib.util
import os
import re
from decimal import Decimal as D
from pathlib import Path

import pytest
from alembic.config import Config
from alembic.migration import MigrationContext
from alembic.operations import Operations
from alembic.script import ScriptDirectory
from sqlalchemy import select, text
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine
from sqlalchemy.pool import NullPool
from payroll_historical_tax_policy_fixture import historical_tax_engine

pytestmark = [pytest.mark.asyncio, pytest.mark.skipif(
    os.getenv("RUN_POSTGRES_E2E") != "1", reason="Isolated PostgreSQL required")]
ROOT = Path(__file__).resolve().parents[2]
REVISION = "p13taxpol261207"
TABLES = (
    "payroll_tax_policy_correction_requests",
    "payroll_tax_policy_correction_reviews",
    "payroll_calculation_tax_policy_bindings",
)


def _urls():
    runtime = make_url(os.environ["DATABASE_URL"])
    owner = make_url(os.environ["ERP_TEST_OBSERVER_DATABASE_URL"])
    assert re.fullmatch(r"erp_r3_copy_[0-9a-f]{16}", runtime.database or "")
    assert runtime.database == owner.database
    assert runtime.username == "erp_user" and owner.username == "anastasia"
    if "host" in runtime.query:
        from payroll_migrated_evidence_fixtures import require_private_socket
        require_private_socket(runtime, owner)
    else:
        assert runtime.host in ("localhost", "127.0.0.1", "::1")
        assert owner.host in (None, "localhost", "127.0.0.1", "::1")
        assert (runtime.port or 5432) == (owner.port or 5432) == 5432
        assert not runtime.query and not owner.query
    return runtime.set(drivername="postgresql+asyncpg"), owner.set(drivername="postgresql+asyncpg")


def _migration():
    path = ROOT / "alembic/versions/p13taxpol261207_historical_tax_policy_corrections.py"
    spec = importlib.util.spec_from_file_location("tax_policy_full_migration", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


async def _identity(conn, database, role):
    assert await conn.scalar(text("SELECT current_database()")) == database
    assert await conn.scalar(text("SELECT current_user")) == role


async def _head(conn):
    return list((await conn.execute(text("SELECT version_num FROM public.alembic_version ORDER BY version_num"))).scalars())


async def _acl(conn):
    # Canonical grants across every public table/sequence, column ACLs and
    # ownership. The test itself never grants/revokes runtime privileges.
    objects = (await conn.execute(text("""
        SELECT c.relname,c.relkind,pg_get_userbyid(c.relowner),pg_get_userbyid(a.grantor),
               CASE WHEN a.grantee=0 THEN 'PUBLIC' ELSE pg_get_userbyid(a.grantee) END,
               a.privilege_type,a.is_grantable
          FROM pg_class c JOIN pg_namespace n ON n.oid=c.relnamespace
          CROSS JOIN LATERAL aclexplode(coalesce(c.relacl,
            acldefault(CASE WHEN c.relkind='S' THEN 'S'::"char" ELSE 'r'::"char" END,c.relowner))) a
         WHERE n.nspname='public' AND c.relkind IN ('r','p','S') ORDER BY 1,2,3,4,5,6,7
    """))).all()
    columns = (await conn.execute(text("""
        SELECT c.relname,p.attname,pg_get_userbyid(a.grantor),
               CASE WHEN a.grantee=0 THEN 'PUBLIC' ELSE pg_get_userbyid(a.grantee) END,
               a.privilege_type,a.is_grantable
          FROM pg_class c JOIN pg_namespace n ON n.oid=c.relnamespace
          JOIN pg_attribute p ON p.attrelid=c.oid AND p.attnum>0 AND NOT p.attisdropped
          CROSS JOIN LATERAL aclexplode(p.attacl) a
         WHERE n.nspname='public' AND c.relkind IN ('r','p') ORDER BY 1,2,3,4,5,6
    """))).all()
    return [tuple(row) for row in objects], [tuple(row) for row in columns]


async def _schema(conn):
    # Object OIDs and physical attribute ordinals change during DROP/CREATE;
    # semantic definitions, owners, constraints, indexes and guards must not.
    queries = {
        "columns": """
            SELECT c.relname,a.attname,format_type(a.atttypid,a.atttypmod),a.attnotnull,
                   pg_get_expr(d.adbin,d.adrelid),a.attidentity,a.attgenerated
              FROM pg_class c JOIN pg_namespace n ON n.oid=c.relnamespace
              JOIN pg_attribute a ON a.attrelid=c.oid AND a.attnum>0 AND NOT a.attisdropped
              LEFT JOIN pg_attrdef d ON d.adrelid=c.oid AND d.adnum=a.attnum
             WHERE n.nspname='public' AND c.relkind IN ('r','p') ORDER BY 1,2
        """,
        "constraints": """
            SELECT c.relname,k.conname,k.contype,k.condeferrable,k.condeferred,k.convalidated,
                   pg_get_constraintdef(k.oid,true)
              FROM pg_constraint k JOIN pg_class c ON c.oid=k.conrelid
              JOIN pg_namespace n ON n.oid=c.relnamespace
             WHERE n.nspname='public' ORDER BY 1,2
        """,
        "indexes": """
            SELECT c.relname,i.relname,pg_get_indexdef(i.oid)
              FROM pg_index x JOIN pg_class c ON c.oid=x.indrelid
              JOIN pg_class i ON i.oid=x.indexrelid JOIN pg_namespace n ON n.oid=c.relnamespace
             WHERE n.nspname='public' ORDER BY 1,2
        """,
        "guards": """
            SELECT c.relname,t.tgname,t.tgenabled,t.tgdeferrable,t.tginitdeferred,
                   pg_get_triggerdef(t.oid,true)
              FROM pg_trigger t JOIN pg_class c ON c.oid=t.tgrelid
              JOIN pg_namespace n ON n.oid=c.relnamespace
             WHERE n.nspname='public' AND NOT t.tgisinternal ORDER BY 1,2
        """,
        "functions": """
            SELECT p.proname,pg_get_function_identity_arguments(p.oid),pg_get_userbyid(p.proowner),
                   p.prosecdef,p.proconfig,pg_get_functiondef(p.oid)
              FROM pg_proc p JOIN pg_namespace n ON n.oid=p.pronamespace
             WHERE n.nspname='public' AND p.proname LIKE 'erp_tax_policy_%' ORDER BY 1,2
        """,
    }
    result = {}
    for key, query in queries.items():
        result[key] = [tuple(row) for row in (await conn.execute(text(query))).all()]
    return result


async def _runtime_permissions(conn):
    assert await conn.scalar(text("SELECT current_user")) == "erp_user"
    assert (await conn.execute(text("""
        SELECT rolsuper,rolcreaterole,rolbypassrls FROM pg_roles WHERE rolname=current_user
    """))).one() == (False, False, False)
    assert not await conn.scalar(text("SELECT pg_has_role(current_user,'erp_snapshot_owner','MEMBER')"))
    for table in TABLES:
        qualified = "public." + table
        assert (await conn.execute(text("""
            SELECT has_table_privilege(current_user,:table,'SELECT'),
                   has_table_privilege(current_user,:table,'INSERT'),
                   has_table_privilege(current_user,:table,'UPDATE'),
                   has_table_privilege(current_user,:table,'DELETE'),
                   has_table_privilege(current_user,:table,'TRUNCATE'),
                   has_table_privilege(current_user,:table,'REFERENCES'),
                   has_table_privilege(current_user,:table,'TRIGGER')
        """), {"table": qualified})).one() == (True, True, False, False, False, False, False)
        assert await conn.scalar(text("SELECT pg_get_userbyid(relowner) FROM pg_class WHERE oid=to_regclass(:table)"),
                                 {"table": qualified}) != "erp_user"
        assert (await conn.execute(text("""
            SELECT has_sequence_privilege(current_user,:sequence,'USAGE'),
                   has_sequence_privilege(current_user,:sequence,'SELECT'),
                   has_sequence_privilege(current_user,:sequence,'UPDATE')
        """), {"sequence": qualified + "_id_seq"})).one() == (True, True, False)


async def test_empty_tax_policy_migration_roundtrip_preserves_schema_guards_acl_and_head():
    runtime_url, owner_url = _urls()
    runtime = create_async_engine(runtime_url, poolclass=NullPool)
    owner = create_async_engine(owner_url, poolclass=NullPool)
    migration = _migration()
    config = Config(str(ROOT / "alembic.ini"))
    config.set_main_option("script_location", str(ROOT / "alembic"))
    expected_head = ScriptDirectory.from_config(config).get_current_head()
    assert migration.revision == REVISION
    from test_payroll_psp_cutover_migration_postgresql import _migration as descendants_migration, _schema as full_schema
    descendants = descendants_migration()

    async def change(conn, operation):
        def execute(sync):
            with Operations.context(MigrationContext.configure(sync)):
                operation()
        await conn.run_sync(execute)

    try:
        async with runtime.connect() as conn:
            await _identity(conn, runtime_url.database, "erp_user")
            await _runtime_permissions(conn)
        async with owner.connect() as conn:
            await _identity(conn, owner_url.database, "anastasia")
            assert await _head(conn) == [expected_head]
            before_schema, before_acl = await full_schema(conn), await _acl(conn)
            assert len(before_schema["functions"]) == 15
            for table in TABLES:
                assert await conn.scalar(text(f'SELECT count(*) FROM public."{table}"')) == 0
            assert await conn.scalar(text("SELECT count(*) FROM public.payroll_employee_tax_profiles WHERE correction_scope_id IS NOT NULL")) == 0
            assert await conn.scalar(text("SELECT count(*) FROM public.payroll_statutory_base_rules WHERE correction_scope_id IS NOT NULL")) == 0
            assert await conn.scalar(text("SELECT count(*) FROM public.payroll_sick_correction_applications WHERE source_kind='tax_policy'")) == 0
            await conn.rollback()
            transaction = await conn.begin()
            try:
                await change(conn, descendants.downgrade)
                baseline_schema = await _schema(conn)
                await change(conn, migration.downgrade)
                for table in TABLES:
                    assert await conn.scalar(text("SELECT to_regclass(:table)"), {"table": "public." + table}) is None
                assert not (await _schema(conn))["functions"]
                assert await conn.scalar(text("""
                    SELECT count(*) FROM information_schema.columns WHERE table_schema='public'
                      AND table_name IN ('payroll_employee_tax_profiles','payroll_statutory_base_rules')
                      AND column_name IN ('correction_scope_id','supersedes_id')
                """)) == 0
                await change(conn, migration.upgrade)
                assert await _schema(conn) == baseline_schema
                await change(conn, descendants.upgrade)
                assert await full_schema(conn) == before_schema
                assert await _acl(conn) == before_acl
                assert await _head(conn) == [expected_head]
                # Probe actual runtime ACLs on the uncommitted recreated objects
                # without adding privileges, role membership or fixture grants.
                await conn.execute(text("SET LOCAL ROLE erp_user"))
                await _runtime_permissions(conn)
                await conn.execute(text("RESET ROLE"))
            finally:
                await transaction.rollback()
        async with owner.connect() as conn:
            assert await full_schema(conn) == before_schema
            assert await _acl(conn) == before_acl
            assert await _head(conn) == [expected_head]
        async with runtime.connect() as conn:
            await _runtime_permissions(conn)
    finally:
        await runtime.dispose()
        await owner.dispose()


async def test_full_migrated_owner_paid_tax_policy_correction_and_second_standard_commit(historical_tax_engine):
    # Exact pre-PSP owner diagnostic. Current native PSP and runtime ACLs have separate acceptance.
    runtime_url = owner_url = historical_tax_engine.url
    from test_payroll_tax_policy_corrections_postgresql import (
        _setup, _request, _apply, _request_data, _profile_change, _new_rows,
        _rows, _retained, HISTORY_MODELS, CORRECTED_ON,
    )
    from app.models.payroll_tax import PayrollEmployeeTaxProfile as Profile
    from app.services.payroll_sick_settlement_service import sick_settlement_summary
    engine = historical_tax_engine
    try:
        async with engine.connect() as conn:
            await _identity(conn, runtime_url.database, "anastasia")
            assert await _head(conn) == [REVISION]
            before_acl = await _acl(conn)
        async with AsyncSession(engine, expire_on_commit=False) as db:
            case = await _setup(db, paid_fraction=D(1))
            old = await _rows(db, case.company.id, HISTORY_MODELS)
            request = await _request(db, case)
            first = await _apply(db, case, request)
            await db.commit()  # All deployed deferred completion guards execute.
            _, first_taxes, _ = await _new_rows(db, first)
            assert first_taxes[0].net_amount == D("17228")
            profile = await db.scalar(select(Profile).where(Profile.correction_scope_id == request.id))
            next_request = await _request(db, case, _request_data(
                case, key="full-migrated-standard", anchor=first.payroll_calculation_ids[0],
                profiles=[_profile_change(case, category="standard", predecessor=profile.id)],
            ))
            second = await _apply(db, case, next_request)
            await db.commit()
            calculations, taxes, _ = await _new_rows(db, second)
            assert calculations[0].revision == 3 and taxes[0].net_amount == D("16940")
            state = await sick_settlement_summary(db, company_id=case.company.id,
                calculation_id=calculations[0].id, as_of=CORRECTED_ON)
            assert state["employee_settled"] == D("16940")
            assert state["employee_due"] == state["employee_overpayment"] == 0
            await _retained(db, case.company.id, old)
            assert (await _apply(db, case, next_request)).id == second.id
        async with engine.connect() as conn:
            assert await _head(conn) == [REVISION]
            assert await _acl(conn) == before_acl
    finally:
        await engine.dispose()

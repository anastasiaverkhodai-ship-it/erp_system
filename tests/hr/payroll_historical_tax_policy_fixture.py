"""Exact pre-PSP regression in its own disposable, fully migrated database.

This owner-role historical diagnostic is separate from current runtime-role
acceptance. Synthetic old 1600 benefits remain preservation witnesses only.
No current migration guard or production privilege is disabled or changed.
"""
from contextlib import ExitStack
import asyncio
import json
import os
from pathlib import Path
import sys
from unittest.mock import patch
from uuid import uuid4

import pytest_asyncio
from sqlalchemy import text
from sqlalchemy.ext.asyncio import create_async_engine
from sqlalchemy.pool import NullPool


@pytest_asyncio.fixture(scope='module')
async def historical_tax_engine():
    from test_payroll_tax_policy_correction_migration_postgresql import _urls
    from test_payroll_psp_cutover_migration_postgresql import _old_mappers, _historical_python
    import test_payroll_tax_policy_corrections_postgresql as suite
    runtime, observer = _urls()
    name = 'erp_r3_copy_' + uuid4().hex[:16]
    admin_url = observer.set(database='postgres')
    owner_url = observer.set(database=name)
    admin = create_async_engine(admin_url, isolation_level='AUTOCOMMIT', poolclass=NullPool)
    engine = create_async_engine(owner_url, poolclass=NullPool)
    root = Path(__file__).resolve().parents[2]
    log_path = Path(os.environ['ERP_TEST_SQL_TABLE_AUDIT']).with_name('historical_tax_regression_' + name + '.json')
    report = dict(database=name, baseline_revision='p13taxpol261207', source_commit='d4cacd4671b388674b6b8b29392eab045754bc79',
                  role='anastasia', scope='historical-owner-diagnostic', production_accessed=False, created=False, cleanup=False)
    mapper_registry = None
    try:
        async with admin.connect() as conn:
            await conn.execute(text(f'CREATE DATABASE "{name}" OWNER erp_user TEMPLATE template0'))
            report['created'] = True
        env = dict(os.environ, DATABASE_URL=owner_url.render_as_string(hide_password=False), PYTHONDONTWRITEBYTECODE='1')
        for key in ('ERP_MIGRATION_DATABASE_URL', 'ERP_MIGRATION_OWNER_ROLE'):
            env.pop(key, None)
        process = await asyncio.create_subprocess_exec(sys.executable, '-m', 'alembic', 'upgrade', 'p13taxpol261207',
            cwd=root, env=env, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT)
        output, _ = await asyncio.wait_for(process.communicate(), timeout=180)
        report['migration_exit'] = process.returncode
        assert process.returncode == 0, output.decode(errors='replace')[-6000:]
        async with engine.connect() as conn:
            assert await conn.scalar(text('SELECT current_database()')) == name
            assert await conn.scalar(text('SELECT current_user')) == 'anastasia'
            assert await conn.scalar(text('SELECT version_num FROM alembic_version')) == 'p13taxpol261207'
            mapper_registry, old_result, old_line = await _old_mappers(conn)
        new_result, new_line = suite.Result, suite.Line
        with ExitStack() as stack:
            stack.enter_context(_historical_python(old_result, old_line))
            # Keep every original history assertion, projected onto real old columns.
            for key in ('HISTORY_MODELS', 'APPLICATION_MODELS'):
                models = tuple(old_result if item is new_result else old_line if item is new_line else item
                               for item in getattr(suite, key))
                stack.enter_context(patch.object(suite, key, models))
            yield engine
    finally:
        if mapper_registry is not None:
            mapper_registry.dispose()
        await engine.dispose()
        if report['created']:
            async with admin.connect() as conn:
                await conn.execute(text(f'DROP DATABASE "{name}"'))
                report['cleanup'] = not bool(await conn.scalar(text('SELECT 1 FROM pg_database WHERE datname=:name'), {'name': name}))
        await admin.dispose()
        log_path.write_text(json.dumps(report, indent=2))
        assert report['cleanup'], report

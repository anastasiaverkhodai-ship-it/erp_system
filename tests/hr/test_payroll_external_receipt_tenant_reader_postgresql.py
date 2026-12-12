"""Real PostgreSQL tenant and denial scenarios."""

import os
from pathlib import Path
import re
import stat

import asyncpg
import pytest
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import create_async_engine

from app.services.payroll_external_receipt_tenant_reader import (
    ReceiptTenantAccessDenied,
    ReceiptTenantReaderUnavailable,
    read_receipt_lifecycle,
)

pytestmark = pytest.mark.asyncio


def settings():
    """Never infer a PostgreSQL host, database or credentials from defaults."""
    db = os.environ.get("ERP_R12G2C_DATABASE", "")
    directory = os.environ.get("ERP_TEST_ADMIN_SOCKET", "")
    port = os.environ.get("PGPORT", "")
    if not (
        os.environ.get("RUN_POSTGRES_E2E") == "1"
        and re.fullmatch(r"erp_r12g2c1_[0-9a-f]{16}", db)
        and db == os.environ.get("PGDATABASE")
        and directory == os.environ.get("PGHOST")
        and os.environ.get("ERP_TEST_ADMIN_USER") == "anastasia"
        and os.environ.get("PGUSER") == "anastasia"
        and re.fullmatch(r"[1-9][0-9]{0,4}", port)
        and int(port) <= 65535
    ):
        pytest.fail("Disposable tenant-reader PostgreSQL environment required")

    runtime = make_url(os.environ["DATABASE_URL"])
    if not (
        runtime.drivername == "postgresql+asyncpg"
        and runtime.username == "erp_user" and runtime.password is None
        and runtime.host is None and runtime.port is None
        and runtime.database == db
        and dict(runtime.query) == {"host": directory, "port": port}
    ):
        pytest.fail("Runtime must identify the same private PostgreSQL socket")

    folder = Path(directory)
    sock = folder / (".s.PGSQL." + port)
    if not (
        folder.is_absolute() and folder.resolve() == folder
        and re.fullmatch(r"p13cluster_[a-z0-9_]{6,32}", folder.name)
        and folder.is_dir() and folder.stat().st_uid == os.getuid()
        and not folder.stat().st_mode & 0o077
        and (folder / "pg").resolve() == folder / "pg"
        and (folder / "pg" / "PG_VERSION").is_file()
        and stat.S_ISSOCK(sock.lstat().st_mode)
        and sock.stat().st_uid == os.getuid()
    ):
        pytest.fail("Owned private PostgreSQL cluster directory required")
    return db, directory, int(port)


async def verified_admin_connection():
    # The service tests use the original trusted admin reader. The negative
    # test below must still demonstrate that erp_user cannot read the view.
    db, directory, port = settings()
    conn = await asyncpg.connect(
        database=db, host=directory, port=port, user="anastasia",
        server_settings={"default_transaction_read_only": "on"},
        timeout=6, command_timeout=30,
    )
    try:
        actual = await conn.fetchrow("""
            SELECT current_database(), session_user, current_user,
                   current_setting('data_directory'), current_setting('port'),
                   current_setting('unix_socket_directories'),
                   current_setting('listen_addresses'), inet_server_addr() IS NULL,
                   current_setting('transaction_read_only'),
                   current_setting('unix_socket_permissions')
        """)
        if tuple(actual)[:9] != (
            db, "anastasia", "anastasia", str(Path(directory) / "pg"),
            str(port), directory, "", True, "on",
        ) or int(actual[9], 8) != 0o700:
            pytest.fail("Refusing unexpected server, database or session identity")
        if not await conn.fetchval("""
            SELECT NOT has_table_privilege('erp_user',
                'public.payroll_external_receipt_lifecycle', 'SELECT')
              AND NOT pg_has_role('erp_user', 'erp_receipt_reader', 'MEMBER')
              AND NOT pg_has_role('erp_user', 'erp_snapshot_owner', 'MEMBER')
        """):
            pytest.fail("Unexpected receipt access for application role")
        return conn
    except BaseException:
        await conn.close()
        raise


async def connect():
    return create_async_engine(
        "postgresql+asyncpg://",
        async_creator=verified_admin_connection,
        pool_pre_ping=True,
    )


@pytest.mark.parametrize(
    "actor,company,count",
    [
        (1,1,2),
        (2,2,1),
    ],
)
async def test_authorized_tenant_only(actor, company, count):
    engine = await connect()

    try:
        async with engine.connect() as conn:
            output = await read_receipt_lifecycle(
                conn,
                company_id=company,
                authenticated_actor_id=actor,
            )

        assert len(output["records"]) == count
        assert all(
            row["company_id"] == company
            for row in output["records"]
        )
        assert output["official_generation"] == "BLOCKED"
        assert output["issuer_identity"] == "NOT_VERIFIED"
        assert output["actual_withholding"] == "NOT_VERIFIED"
    finally:
        await engine.dispose()


@pytest.mark.parametrize(
    "actor,company",
    [
        (1,2),
        (2,1),
        (3,1),
        (4,1),
        (4,2),
        (999,1),
    ],
)
async def test_unauthorized_actor_denied(actor, company):
    engine = await connect()

    try:
        async with engine.connect() as conn:
            with pytest.raises(ReceiptTenantAccessDenied):
                await read_receipt_lifecycle(
                    conn,
                    company_id=company,
                    authenticated_actor_id=actor,
                )
    finally:
        await engine.dispose()


@pytest.mark.parametrize(
    "actor,company,limit",
    [
        (1,0,100),
        (0,1,100),
        (1,1,0),
        (1,1,501),
        (True,1,100),
        (1,True,100),
    ],
)
async def test_invalid_parameters_fail_closed(
    actor, company, limit
):
    engine = await connect()

    try:
        async with engine.connect() as conn:
            with pytest.raises(ValueError):
                await read_receipt_lifecycle(
                    conn,
                    company_id=company,
                    authenticated_actor_id=actor,
                    limit=limit,
                )
    finally:
        await engine.dispose()


async def test_application_role_cannot_read_lifecycle():
    conn = await verified_admin_connection()

    try:
        async with conn.transaction():
            await conn.execute("SET LOCAL ROLE erp_user")
            assert await conn.fetchval("SELECT current_user") == "erp_user"

            with pytest.raises(
                asyncpg.InsufficientPrivilegeError
            ):
                async with conn.transaction():
                    await conn.fetch(
                        "SELECT * FROM public."
                        "payroll_external_receipt_lifecycle"
                    )
    finally:
        await conn.close()


async def test_untrusted_executor_fails_closed():
    class BlockedExecutor:
        async def execute(self, *_args, **_kwargs):
            raise PermissionError("No approved DB connection")

    with pytest.raises(ReceiptTenantReaderUnavailable):
        await read_receipt_lifecycle(
            BlockedExecutor(),
            company_id=1,
            authenticated_actor_id=1,
        )

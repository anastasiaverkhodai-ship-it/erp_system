"""Private cluster only. The FX grants come from the actual migration."""
import json
import os

import pytest
import pytest_asyncio
from sqlalchemy import text
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import create_async_engine
from sqlalchemy.pool import NullPool

from app.services import fx_rates
from treasury_fixtures import _profit_runtime, _management_runtime, _treasury_runtime, treasury_db


@pytest_asyncio.fixture(scope="module")
async def _fx_runtime(_treasury_runtime, request):
    if request.module.__name__.split(".")[-1] != "test_fx_opening_postgresql":
        yield _treasury_runtime
        return
    from tests.hr.payroll_migrated_evidence_fixtures import require_private_socket
    observer = make_url(os.environ["ERP_TEST_OBSERVER_DATABASE_URL"])
    directory = require_private_socket(_treasury_runtime, observer)
    engine = create_async_engine(observer, poolclass=NullPool)
    undo = []
    try:
        async with engine.begin() as conn:
            assert await conn.scalar(text("select current_database()")) == _treasury_runtime.database
            assert await conn.scalar(text("show data_directory")) == str(directory / "pg")
            assert not await conn.scalar(text("show listen_addresses"))
            assert await conn.scalar(text("select version_num from alembic_version")) == "p20ctl261214"
            for privilege, check in (
                ("INSERT ON public.opening_balances", "has_table_privilege('erp_user','opening_balances','INSERT')"),
                ("UPDATE (id) ON public.opening_balances",
                 "has_column_privilege('erp_user','opening_balances','id','UPDATE')"),
                ("USAGE ON SEQUENCE public.opening_balances_id_seq",
                 "has_sequence_privilege('erp_user','opening_balances_id_seq','USAGE')"),
            ):
                if not await conn.scalar(text("SELECT " + check)):
                    await conn.execute(text("GRANT " + privilege + " TO erp_user"))
                    undo.append("REVOKE " + privilege + " FROM erp_user")
        try:
            yield _treasury_runtime
        finally:
            async with engine.begin() as conn:
                for command in reversed(undo):
                    await conn.execute(text(command))
    finally:
        await engine.dispose()


@pytest_asyncio.fixture
async def fx_db(_fx_runtime, treasury_db):
    # Both parent fixtures validate the revision through the observer, never through the restricted role.
    assert await treasury_db.scalar(text("SELECT has_table_privilege('fx_events','INSERT')"))
    assert not await treasury_db.scalar(text("SELECT has_table_privilege('fx_events','UPDATE,DELETE,TRUNCATE')"))
    yield treasury_db


@pytest.fixture
def fx_feed(monkeypatch):
    # Synthetic rates for deterministic arithmetic, using the same parser as the real NBU client.
    rates = {("USD", "2025-01-15"): "42.0000", ("USD", "2025-01-31"): "43.0000",
             ("USD", "2025-02-01"): "41.5000", ("EUR", "2025-01-15"): "44.0000",
             ("EUR", "2025-01-31"): "41.2500"}

    async def fetch(code, day):
        rate = rates.get((code, day.isoformat()))
        if not rate:
            raise fx_rates.RateError("Немає даних НБУ.")
        row = dict(cc=code, exchangedate=day.strftime("%d.%m.%Y"), r030=840 if code == "USD" else 978,
                   rate="RATE", rate_per_unit="RATE", units=1, txt="SYNTHETIC")
        return fx_rates.parse_rate(code, day, json.dumps([row]).replace('"RATE"', rate))

    monkeypatch.setattr(fx_rates, "fetch_rate", fetch)
    return rates

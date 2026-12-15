"""Run existing cash checks with their disposable role grants and an isolated event loop."""
import pytest_asyncio
from treasury_fixtures import _profit_runtime, _management_runtime, _treasury_runtime
from app.core.database import engine
from test_cash_direct_sql_postgresql import test_direct_sql_cash_status_change_is_rejected
from test_cash_physical_concurrency_postgresql import test_same_desk_concurrent_outgoing_and_backdated_overdraft


@pytest_asyncio.fixture(autouse=True)
async def disposable_runtime(_treasury_runtime):
    try:
        yield
    finally:
        await engine.dispose()

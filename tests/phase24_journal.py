"""Run existing journal checks with their disposable role grants and an isolated event loop."""
import pytest_asyncio
from profit_tax_fixtures import _profit_runtime
from app.core.database import engine
from test_posted_journal_header_security_postgresql import (
    test_finalized_journal_header_is_immutable, test_runtime_database_role_audit,
)


@pytest_asyncio.fixture(autouse=True)
async def disposable_runtime(_profit_runtime):
    try:
        yield
    finally:
        await engine.dispose()

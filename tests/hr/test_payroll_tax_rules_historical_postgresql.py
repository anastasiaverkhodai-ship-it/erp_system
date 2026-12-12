"""Retain the complete pre-PSP rule regression on a separate migrated database."""
import pytest

from payroll_historical_tax_policy_fixture import historical_tax_engine
from test_payroll_tax_rules_postgresql import _exercise_tax_rules


@pytest.mark.asyncio
async def test_pre_psp_tax_rules_with_sourced_salary(historical_tax_engine):
    await _exercise_tax_rules(historical_tax_engine, current=False)

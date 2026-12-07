"""A dated USC floor must retain the rule that actually establishes it."""
import os
from datetime import date
from decimal import Decimal as D
import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from test_employee_foundation import employee_engine
from test_payroll_dated_employee_statutory_postgresql import setup
from app.models.payroll_statutory import PayrollStatutoryRate,PayrollStatutoryResultLine as Line
from app.models.payroll_tax import PayrollStatutoryBaseRule
from app.services.payroll_statutory_service import calculate_payroll_statutory_result
pytestmark=[pytest.mark.asyncio,pytest.mark.skipif(os.getenv('RUN_POSTGRES_E2E')!='1',reason='Isolated PostgreSQL required')]

async def test_midmonth_floor_is_assigned_only_to_its_own_rule_group(employee_engine):
    async with AsyncSession(employee_engine,expire_on_commit=False) as db:
        company,user,employee,contract,calc=await setup(db)
        # Synthetic pre-result policy: two documented rate intervals, both 22%.
        rate=await db.scalar(select(PayrollStatutoryRate).where(PayrollStatutoryRate.company_id==company.id,
            PayrollStatutoryRate.employee_id==employee.id))
        rate.rate=D('.22')
        rule=PayrollStatutoryBaseRule(company_id=company.id,component='unified_social_contribution',
            employment_kind='primary',base_mode='gross',benefit_amount=0,minimum_base_amount=30000,
            maximum_base_amount=40000,exemption_applies=False,rule_code='SYNTHETIC_LATE_FLOOR',
            rule_version='1',effective_from=date(2026,9,15),created_by=user.id)
        db.add(rule);await db.flush()
        result=await calculate_payroll_statutory_result(db,company_id=company.id,payroll_calculation_id=calc.id,actor_user_id=user.id)
        rows=list((await db.scalars(select(Line).where(Line.payroll_statutory_result_id==result.id,
            Line.component=='unified_social_contribution').order_by(Line.rate_effective_from))).all())
        assert len(rows)==2
        early,late=rows
        assert early.base_amount==10000 and early.minimum_base_amount_applied is None and early.source_base_rule_id is None
        assert late.base_amount==20000 and late.minimum_base_amount_applied==30000 and late.source_base_rule_id==rule.id
        assert late.rate_effective_from==date(2026,9,15)
        assert result.employer_contribution_amount==6600
        assert (await calculate_payroll_statutory_result(db,company_id=company.id,payroll_calculation_id=calc.id,actor_user_id=user.id)).id==result.id

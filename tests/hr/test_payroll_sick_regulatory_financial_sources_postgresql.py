"""Expanded sick-leave sources reach financial review, never official filing.

Synthetic documents exercise actual PostgreSQL calculation/statutory services.
These checks do not approve D1 categories, 4DF mappings or issuer evidence.
"""
import copy
import os
from decimal import Decimal as D

import pytest
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy import select
from test_employee_foundation import employee_engine
from test_payroll_sick_accounting import sick_accounting_setup
from app.models.employee import Employee
from app.models.payroll import PayrollCalculationLine
from app.models.payroll_sick_leave import PayrollSickLeaveCalculation
from app.services.payroll_regulatory_d1_review_projection import build_verified_d1_review
from app.services.payroll_regulatory_readiness_service import payroll_regulatory_readiness
from app.services.payroll_regulatory_source_reconciliation import reconcile_regulatory_sources
from app.services.payroll_regulatory_persisted_source_verifier import (
    verify_persisted_payroll_sources, PersistedSourceIntegrityError,
)

pytestmark = [pytest.mark.asyncio, pytest.mark.skipif(
    os.getenv('RUN_POSTGRES_E2E') != '1', reason='PostgreSQL required')]

SCENARIOS = [
    pytest.param({}, id='ordinary'),
    pytest.param({'child_care': True}, id='child-care'),
    pytest.param({'external': True}, id='external-secondary'),
    pytest.param({'child_care': True, 'external': True}, id='external-child-care'),
    pytest.param({'short_period': True}, id='short-reference'),
    pytest.param({'excluded_reference': True}, id='excluded-reference'),
    pytest.param({'excluded_reference': True, 'child_care': True, 'external': True}, id='excluded-external-child-care'),
]


@pytest.mark.parametrize('scenario', SCENARIOS)
async def test_expanded_sick_sources_reconcile_d1_and_4df_financial_review(employee_engine, scenario):
    async with AsyncSession(employee_engine, expire_on_commit=False) as db:
        company, actor, contract, calc, line, statutory, _ = await sick_accounting_setup(db, **scenario)
        employee = await db.get(Employee, contract.employee_id)
        if not employee.tax_number:
            employee.tax_number = '1234567890'  # synthetic test identity
            await db.flush()
        ids = company.id, calc.id
        sick = await db.get(PayrollSickLeaveCalculation, line.source_sick_leave_calculation_id)
        assert sick.sick_pay_amount == line.amount == D('800')
        assert sick.insurer_amount == (D('800') if scenario.get('child_care') else D('400'))
        persisted_lines = list((await db.scalars(select(PayrollCalculationLine).where(
            PayrollCalculationLine.company_id == company.id,
            PayrollCalculationLine.payroll_calculation_id == calc.id))).all())
        assert sum(item.amount for item in persisted_lines) == statutory.gross_amount == D('3900')
        args = dict(company_id=company.id, payroll_period_id=calc.payroll_period_id)
        d1 = await build_verified_d1_review(db, **args)
        assert d1['source_count'] == 1
        assert d1['review_only'] and not d1['approved_normative_mapping']
        assert d1['official_statutory_generation'] == 'BLOCKED'
        assert D(d1['gross_total']) == D('3900')
        assert D(d1['employer_contribution_total']) == D('858')
        assert d1['rows'][0]['payroll_calculation_id'] == calc.id
        assert d1['rows'][0]['employment_contract_id'] == contract.id
        for kind in ('d1', '4df'):
            readiness = await payroll_regulatory_readiness(db, **args, report_kind=kind)
            assert not readiness['ready']
            assert 'DATED_STATUTORY_FORM_MAPPING_MISSING' in readiness['blocking_issues']
            verified = await verify_persisted_payroll_sources(db, **args, readiness=readiness)
            assert verified['verified'] and not verified['statutory_approved']
            totals = reconcile_regulatory_sources(readiness)
            assert (totals.gross, totals.pit, totals.military_levy, totals.usc, totals.net) == (
                D('3900'), D('702'), D('195'), D('858'), D('3003'))
            # Independently requery PostgreSQL: reject forged totals, ownership,
            # or incomplete components, even when the caller supplied a payload.
            for field, value in (('gross_amount', D('3901')), ('employee_id', employee.id + 100000)):
                altered = copy.deepcopy(readiness)
                altered['calculation_sources'][0][field] = value
                with pytest.raises(PersistedSourceIntegrityError, match='mismatch'):
                    await verify_persisted_payroll_sources(db, **args, readiness=altered)
            altered = copy.deepcopy(readiness)
            altered['calculation_sources'][0]['components'].pop()
            with pytest.raises(PersistedSourceIntegrityError, match='component set changed'):
                await verify_persisted_payroll_sources(db, **args, readiness=altered)
            with pytest.raises(PersistedSourceIntegrityError, match='scope mismatch'):
                await verify_persisted_payroll_sources(db, company_id=company.id + 100000,
                    payroll_period_id=calc.payroll_period_id, readiness=readiness)
        await db.rollback()
        from app.models.payroll import PayrollCalculation
        assert await db.get(PayrollCalculation, ids[1]) is None

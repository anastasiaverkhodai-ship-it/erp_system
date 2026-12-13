"""Retained PostgreSQL facts and 9 previously absent D5/D6 candidate tags.

All documents and people in these scenarios are synthetic. No submission.
"""
from datetime import date
from decimal import Decimal
import os
from types import SimpleNamespace
from uuid import uuid4

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.company import Company
from app.models.employee import Employee
from app.models.employment_contract import EmploymentContract
from app.models.payroll_d5_professional_evidence import PayrollD5ProfessionalEvidence
from app.models.position import Position
from app.models.user import User
from app.services.employment_event_service import create_employment_event
from app.services.payroll_d6_evidence_service import create_evidence
from app.services.payroll_regulatory_d5_d6_workflow import D5D6WorkflowError
from app.services.payroll_regulatory_personnel_projection import project_documented_personnel
from test_employee_foundation import employee_engine
from test_employment_events import event as hr_event
from test_employment_structure import contract as hr_contract, setup as hr_setup
from test_payroll_d6_evidence_postgresql import approve as approve_d6, request as d6_request, reviewer_id
from test_payroll_personnel_reporting_facts_postgresql import personnel_engine, create, review
from test_payroll_psp_claims_postgresql import psp_engine
from test_payroll_regulatory_personnel_projection_postgresql import exact_physical_cells, verify
from test_payroll_regulatory_readiness_postgresql import seed
from test_payroll_tax_policy_corrections_postgresql import tax_engine


pytestmark = [pytest.mark.asyncio, pytest.mark.skipif(
    os.getenv("RUN_POSTGRES_E2E") != "1", reason="Disposable PostgreSQL required")]


async def test_d5_documented_internal_secondary_end(personnel_engine):
    async with AsyncSession(personnel_engine, expire_on_commit=False) as db:
        source = await hr_setup(db)
        primary = await hr_contract(db, source)
        contract = await hr_contract(db, source, number="SECOND", start_date=date(2026, 8, 1),
                                     employment_kind="internal_secondary")
        case = SimpleNamespace(
            company=await db.get(Company, source["company"]), creator=await db.get(User, source["actor"]),
            contract=contract, employee=await db.get(Employee, contract.employee_id),
            reviewer=User(email="synthetic-" + uuid4().hex + "@example.invalid",
                          password_hash="SYNTHETIC", first_name="Independent", last_name="Reviewer", is_active=True))
        db.add(case.reviewer)
        case.employee.tax_number = "0012345678"
        case.employee.middle_name = "Олександрівна"
        await db.flush()
        day = date(2026, 9, 21)
        basis = dict(ground="redundancy", labour_code_provision="40.1", source_reference="SYNTHETIC-D5-ORDER")
        event = await create_employment_event(db, company_id=case.company.id, contract_id=contract.id,
            data=hr_event("termination", day, "SYNTHETIC-D5-TERM", termination_basis=basis), created_by=case.creator.id)
        position = await db.get(Position, contract.position_id)
        evidence = PayrollD5ProfessionalEvidence(company_id=case.company.id, employee_id=case.employee.id,
            employment_contract_id=contract.id, employment_event_id=event.id, position_id=position.id,
            effective_from=contract.start_date, effective_to=day, documented_on=day,
            professional_name="Бухгалтер", profession_code="3433", position_name=position.name,
            employment_category="internal_secondary", evidence_reference="SYNTHETIC secondary job order",
            request_key="SYNTHETIC-D5-TERM-EVIDENCE", created_by=case.creator.id)
        db.add(evidence)
        await db.flush()
        await review(db, case, await create(db, case))
        await db.commit()
        scope = dict(company_id=case.company.id, kind="d5", employment_event_id=event.id)
        for record in (primary, contract, case.employee, event, evidence):
            await db.refresh(record)
        assert primary.employee_id == contract.employee_id == case.employee.id
        assert primary.start_date <= contract.start_date < contract.end_date == day
        assert primary.end_date is None and primary.employment_kind == "primary"
        assert contract.employment_kind == evidence.employment_category == "internal_secondary"
        assert event.request_payload["termination_basis"] == basis
        packet = await verify(db, **scope)
        item, = packet["rows"]
        assert item["source_proof"]["professional_evidence_id"] == evidence.id
        fields = {
            "T1RXXXXG5": "0", "T1RXXXXG7": "2", "T1RXXXXG8S": case.employee.tax_number,
            "T1RXXXXG91S": case.employee.last_name, "T1RXXXXG92S": case.employee.first_name,
            "T1RXXXXG93S": case.employee.middle_name, "T1RXXXXG102D": event.effective_date.strftime("%d%m%Y"),
            "T1RXXXXG11": "1", "T1RXXXXG12": "0", "T1RXXXXG13S": evidence.professional_name,
            "T1RXXXXG14S": evidence.profession_code, "T1RXXXXG15S": position.name,
            "T1RXXXXG16S": event.order_number, "T1RXXXXG17S": "40.1 | SYNTHETIC-D5-ORDER",
        }
        absent = ("T1RXXXXG6", "T1RXXXXG101D", "T1RXXXXG18D", "T1RXXXXG19S", "T1RXXXXG20")
        await exact_physical_cells(db, scope, packet, 0, fields, absent)
        assert await db.scalar(select(EmploymentContract.end_date).where(
            EmploymentContract.id == contract.id, EmploymentContract.company_id == case.company.id)) == day


@pytest.mark.parametrize("quantity", ["15.5", "15.001"])
async def test_d6_documented_minutes_and_identity(personnel_engine, quantity):
    async with AsyncSession(personnel_engine, expire_on_commit=False) as db:
        company, creator, contract, calc, *_ = await seed(db)
        case = SimpleNamespace(company=company, creator=creator, contract=contract,
            employee=await db.get(Employee, contract.employee_id),
            reviewer=SimpleNamespace(id=await reviewer_id(db, company, creator)))
        case.employee.tax_number = "0012345678"
        case.employee.middle_name = "Іванович"
        await db.flush()
        data = d6_request(contract, calc, "SYNTHETIC-D6-MINUTES")
        part, = data.intervals
        part.basis_code_candidate = "ЗПЗ013А1"
        part.unit, part.quantity, part.normal_quantity = "hours", Decimal(quantity), Decimal("160.25")
        evidence = await create_evidence(db, company_id=company.id, actor_id=creator.id, data=data)
        await approve_d6(db, company, case.reviewer.id, evidence)
        await review(db, case, await create(db, case))
        await db.commit()
        scope = dict(company_id=company.id, kind="d6", payroll_period_id=calc.payroll_period_id)
        await db.refresh(evidence)
        await db.refresh(case.employee)
        interval, = evidence.payload["intervals"]
        assert interval["unit"] == "hours" and Decimal(interval["quantity"]) == Decimal(quantity)
        if quantity == "15.001":
            with pytest.raises(D5D6WorkflowError, match="cannot be rounded"):
                await project_documented_personnel(db, **scope)
            assert not db.new and not db.dirty and not db.deleted
            return
        packet = await verify(db, **scope)
        item, = packet["rows"]
        assert item["source_proof"]["evidence_id"] == evidence.id
        assert item["source_proof"]["live_hr_binding_sha256"]
        assert item["checks"] == "FULL_ROW_CONTRACT_CHECKED"
        assert Decimal(interval["quantity"]) * 60 == 15 * 60 + 30
        assert Decimal(interval["normal_quantity"]) * 60 == 160 * 60 + 15
        fields = {
            "T1RXXXXG5": "0", "T1RXXXXG6S": case.employee.tax_number, "T1RXXXXG7S": interval["basis_code_candidate"],
            "T1RXXXXG81S": case.employee.last_name, "T1RXXXXG82S": case.employee.first_name,
            "T1RXXXXG83S": case.employee.middle_name, "T1RXXXXG9": "1", "T1RXXXXG10": "30",
            "T1RXXXXG121": "15", "T1RXXXXG122": "30", "T1RXXXXG132": "160", "T1RXXXXG133": "15",
        }
        absent = ("T1RXXXXG11", "T1RXXXXG131", "T1RXXXXG14S", "T1RXXXXG15D", "T1RXXXXG16", "T1RXXXXG17")
        await exact_physical_cells(db, scope, packet, 0, fields, absent)

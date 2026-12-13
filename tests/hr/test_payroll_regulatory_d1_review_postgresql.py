import pytest

from sqlalchemy.ext.asyncio import AsyncSession

from test_employee_foundation import employee_engine
from test_payroll_tax_policy_corrections_postgresql import tax_engine
from test_payroll_psp_claims_postgresql import psp_engine
from test_payroll_personnel_reporting_facts_postgresql import personnel_engine
from test_payroll_regulatory_readiness_postgresql import seed

from app.services.payroll_regulatory_d1_review_projection import (
    build_verified_d1_review,
)


pytestmark = pytest.mark.asyncio


async def test_real_d1_sources_and_usc_reconcile(employee_engine):
    async with AsyncSession(
        employee_engine,
        expire_on_commit=False,
    ) as db:
        company, user, contract, calculation, *_ = await seed(db)

        # This test needs a complete real statutory source.
        # The synthetic tax identifier is used exclusively in the
        # isolated, rollback-only PostgreSQL test database.
        from app.models.employee import Employee
        from app.services.payroll_regulatory_readiness_service import (
            payroll_regulatory_readiness,
        )

        employee = await db.get(Employee, contract.employee_id)

        assert employee is not None
        assert employee.company_id == company.id

        if not employee.tax_number:
            employee.tax_number = "1234567890"
            await db.flush()

        readiness = await payroll_regulatory_readiness(
            db,
            company_id=company.id,
            payroll_period_id=calculation.payroll_period_id,
            report_kind="d1",
        )

        assert readiness["calculation_sources"]

        for source_row in readiness["calculation_sources"]:
            assert not source_row["issues"], (
                "Incomplete real payroll test source: "
                + repr(source_row["issues"])
            )


        result = await build_verified_d1_review(
            db,
            company_id=company.id,
            payroll_period_id=calculation.payroll_period_id,
        )

        assert result["report_kind"] == "d1"
        assert result["review_only"] is True
        assert result["approved_normative_mapping"] is False
        assert result["official_statutory_generation"] == "BLOCKED"
        assert result["source_count"] > 0
        assert result["rows"]

        calculation_ids = {
            row["payroll_calculation_id"]
            for row in result["rows"]
        }

        assert calculation.id in calculation_ids

        for row in result["rows"]:
            assert row["company_id"] == company.id
            assert row["payroll_period_id"] == (
                calculation.payroll_period_id
            )
            assert row["usc_evidence"]
            assert row["review_only"] is True

        await db.rollback()


async def test_cross_company_d1_sources_rejected(employee_engine):
    async with AsyncSession(
        employee_engine,
        expire_on_commit=False,
    ) as db:
        company, user, contract, calculation, *_ = await seed(db)

        with pytest.raises(Exception):
            await build_verified_d1_review(
                db,
                company_id=company.id + 1000000,
                payroll_period_id=calculation.payroll_period_id,
            )

        await db.rollback()


@pytest.mark.parametrize("peers", [False, True], ids=["primary", "internal_secondary"])
async def test_d1_physical_cells_match_dated_salary_and_documented_facts(personnel_engine, peers):
    """Compare partial J0510111 cells to independently read PostgreSQL sources."""
    from copy import deepcopy
    from decimal import Decimal
    from sqlalchemy import text
    from app.models.employment_event import EmploymentEvent
    from app.services.payroll_regulatory_personnel_projection import (
        FormFieldError, digest, project_documented_personnel, verify_documented_personnel,
    )
    from test_payroll_psp_monthly_postgresql import seed_month, assess
    from test_payroll_personnel_reporting_facts_postgresql import body, create, review

    async with AsyncSession(personnel_engine, expire_on_commit=False) as db:
        case = await seed_month(db, peers=peers)
        case.company.edrpou = "12345678"
        case.employee.tax_number = "0012345678"
        case.employee.middle_name = "SYNTHETIC" if peers else None
        for kind, value in (("citizenship", not peers), ("gender", "Ж")):
            fact = await create(db, case, body(request_key="SYNTHETIC-" + kind, fact_kind=kind, value=value))
            await review(db, case, fact)
        for contract, calc in zip(case.contracts, case.calculations, strict=True):
            day = contract.start_date
            hire = EmploymentEvent(
                company_id=case.company.id, employment_contract_id=contract.id, event_type="hire",
                effective_date=day, order_date=day, order_number=f"SYNTHETIC hire {contract.id}",
                reason="SYNTHETIC persisted hire source", request_key=f"SYNTHETIC-hire-{contract.id}",
                before_state={}, after_state={}, request_payload={}, created_by=case.creator.id,
            )
            db.add(hire)
            await db.flush()
            await assess(db, case, calc)
            for kind in ("nonfixed_work_time", "new_workplace"):
                value = contract.id != case.contract.id
                data = body(request_key=f"SYNTHETIC-{kind}-{contract.id}", fact_kind=kind, value=value,
                            employment_contract_id=contract.id)
                data["document"]["document_kind"] = "employment_order"
                if kind == "new_workplace":
                    data.update(employment_event_id=hire.id, workplace_created_on=day if value else None)
                await review(db, case, await create(db, case, data))
        await db.commit()
        scope = dict(company_id=case.company.id, payroll_period_id=case.period.id, kind="d1")
        packet = await project_documented_personnel(db, **scope)
        assert packet["form_code"] == "J0510111" and packet["review_only"] is True
        assert packet["official_generation"] == "BLOCKED" and packet["official_rows_generated"] == 0
        assert packet["statutory_mapping_approved"] is False
        assert await verify_documented_personnel(db, packet=packet, **scope)
        assert len(packet["rows"]) == len(case.calculations) == (2 if peers else 1)

        # The oracle reads source tables directly. Neither field_contract nor
        # the packet's semantic values supply the expected physical values.
        for calc in case.calculations:
            row, = [r for r in packet["rows"] if r["source_proof"]["payroll_calculation_id"] == calc.id]
            source = (await db.execute(text("""
                SELECT p.year, p.month, e.tax_number, e.first_name, e.last_name, e.middle_name,
                       c.id AS contract_id, c.employment_kind, c.work_arrangement,
                       a.gross_amount, l.amount AS salary, l.id AS earning_id,
                       u.base_amount, u.amount AS usc, u.id AS statutory_id,
                       s.id AS source_id, s.source_amount, s.income_effective_from, s.income_effective_to
                FROM payroll_calculations a
                JOIN payroll_periods p ON (p.company_id,p.id)=(a.company_id,a.payroll_period_id)
                JOIN employment_contracts c ON (c.company_id,c.id)=(a.company_id,a.employment_contract_id)
                JOIN employees e ON (e.company_id,e.id)=(c.company_id,c.employee_id)
                JOIN payroll_calculation_lines l ON (l.company_id,l.payroll_calculation_id)=(a.company_id,a.id)
                JOIN payroll_statutory_results t ON (t.company_id,t.payroll_calculation_id)=(a.company_id,a.id)
                JOIN payroll_statutory_result_lines u ON (u.company_id,u.payroll_statutory_result_id)=(t.company_id,t.id)
                JOIN payroll_statutory_line_sources s ON s.company_id=a.company_id
                  AND s.statutory_line_id=u.id AND s.payroll_calculation_line_id=l.id
                WHERE a.company_id=:company AND a.id=:calc AND l.line_type='salary'
                  AND u.component='unified_social_contribution'
            """), {"company": case.company.id, "calc": calc.id})).mappings().one()
            facts = (await db.execute(text("""
                SELECT f.fact_kind, f.payload->>'value' AS value FROM payroll_personnel_reporting_facts f
                JOIN payroll_personnel_reporting_fact_reviews r
                  ON (r.company_id,r.fact_id)=(f.company_id,f.id)
                WHERE f.company_id=:company AND f.employee_id=:employee
                  AND (f.employment_contract_id IS NULL OR f.employment_contract_id=:contract)
                  AND r.decision='approved' AND r.reviewed_by<>f.created_by
                  AND r.reviewed_fingerprint=f.fingerprint AND r.reviewed_source_sha256=f.source_sha256
            """), {"company": case.company.id, "employee": case.employee.id,
                   "contract": source.contract_id})).all()
            assert len(facts) == 4
            facts = {kind: value for kind, value in facts}
            flags = {"true": "1", "false": "0"}
            assert facts["citizenship"] == ("false" if peers else "true")
            assert facts["new_workplace"] == facts["nonfixed_work_time"] == (
                "false" if source.contract_id == case.contract.id else "true")
            assert row["source_proof"]["earning_line_ids"] == [source.earning_id]
            assert row["source_proof"]["statutory_line_ids"] == [source.statutory_id]
            assert row["source_proof"]["dated_source_ids"] == [source.source_id]
            assert source.income_effective_from == case.period.start_date
            assert source.income_effective_to == case.period.end_date
            assert source.salary == source.source_amount == source.gross_amount == source.base_amount
            assert source.usc == source.base_amount * Decimal("0.22")
            expected = {
                "T1RXXXXG5": flags[facts["citizenship"]],
                "T1RXXXXG7S": source.tax_number,
                "T1RXXXXG101": str(source.month), "T1RXXXXG102": str(source.year),
                "T1RXXXXG111S": source.last_name, "T1RXXXXG112S": source.first_name,
                "T1RXXXXG16": format(source.salary, ".2f"),
                "T1RXXXXG17": format(source.base_amount, ".2f"),
                "T1RXXXXG20": format(source.usc, ".2f"),
                "T1RXXXXG21": str(int(source.employment_kind == "primary")),
                "T1RXXXXG22": str(int(source.work_arrangement == "part_time")),
                "T1RXXXXG24": flags[facts["new_workplace"]],
                "T1RXXXXG26": flags[facts["nonfixed_work_time"]],
            }
            if peers:
                assert source.middle_name == "SYNTHETIC"
                expected["T1RXXXXG113S"] = source.middle_name
            else:
                assert source.middle_name is None
            assert row["physical_xml_candidates"] == expected
            assert row["values"]["gender"] == facts["gender"] == "Ж"
            assert row["checks"] == "PARTIAL_CELLS_ONLY"
            assert "insured_category" in row["missing_required_fields"]
            assert "special_service" in row["missing_required_fields"]
            assert "INDEPENDENT_D1_MAPPING_APPROVAL" in row["unresolved_dependencies"]

        # Independent rehashing cannot insert unsupported cells or silently
        # alter a native value. Exercise each of the 25 section-I tags.
        absent = {"T1RXXXXG" + suffix for suffix in
                  ("6", "8", "9", "12", "13", "14", "15", "18", "19", "23", "25")}
        if not peers:
            absent.add("T1RXXXXG113S")
        cells = packet["rows"][0]["physical_xml_candidates"]
        assert absent.isdisjoint(cells) and len(cells) + len(absent) == 25
        for tag in sorted(set(cells) | absent):
            forged = deepcopy(packet)
            forged["rows"][0]["physical_xml_candidates"][tag] = "1" if cells.get(tag) == "0" else "0"
            del forged["packet_sha256"]
            forged["packet_sha256"] = digest(forged)
            with pytest.raises(FormFieldError, match="current native evidence"):
                await verify_documented_personnel(db, packet=forged, **scope)
        assert not db.new and not db.dirty and not db.deleted
        await db.rollback()

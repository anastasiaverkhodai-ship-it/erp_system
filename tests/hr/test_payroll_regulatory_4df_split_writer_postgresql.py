"""Isolated PostgreSQL production-writer split acceptance.

Real ORM report rows and production writer.
Mocked readiness, mapping approval and posted-payment verification
are explicitly limited to this integration test. Actual posted-payment
verification is covered separately by payment-bridge PostgreSQL tests.
No official mapping or statutory filing authorization is asserted.
"""

from copy import deepcopy
from datetime import date
from decimal import Decimal
from types import SimpleNamespace

import pytest
import pytest_asyncio
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.payroll_regulatory_report import (
    PayrollRegulatoryReport,
    PayrollRegulatoryReportRow,
)
from app.services import payroll_regulatory_form_row_writer as writer
from app.services.payroll_regulatory_report_service import (
    PayrollRegulatoryReportError,
)

pytestmark = pytest.mark.asyncio


@pytest_asyncio.fixture
async def employee_engine():
    """Minimal seed/row-lock ACLs on a fully migrated disposable database.

    Keep migration-owned public tables and their real triggers. Restore added
    privileges after this fixture so subsequent negative tests cannot inherit
    this writer's access. Never change role membership or production ACLs.
    """
    import os
    import re
    from sqlalchemy import text
    from sqlalchemy.engine import make_url
    from sqlalchemy.ext.asyncio import create_async_engine
    from sqlalchemy.pool import NullPool

    assert os.environ.get("RUN_POSTGRES_E2E") == "1"
    runtime = make_url(os.environ["DATABASE_URL"])
    observer = make_url(os.environ["ERP_TEST_OBSERVER_DATABASE_URL"])
    assert re.fullmatch(r"erp_r3_copy_[0-9a-f]{16}", runtime.database or "")
    assert observer.database == runtime.database
    if "host" in runtime.query:
        from payroll_migrated_evidence_fixtures import require_private_socket
        require_private_socket(runtime, observer)
    else:
        assert runtime.host in ("localhost", "127.0.0.1", "::1")
        assert observer.host in (None, "localhost", "127.0.0.1", "::1")
        assert (runtime.port or 5432) == (observer.port or 5432) == 5432
        assert not runtime.query and not observer.query
    assert runtime.username == "erp_user" and observer.username == "anastasia"
    engine = create_async_engine(runtime.set(drivername="postgresql+asyncpg"),
        poolclass=NullPool, connect_args={"server_settings": {"search_path": "public"}})
    owner = create_async_engine(observer.set(drivername="postgresql+asyncpg"), poolclass=NullPool)
    tables = (
        "companies", "users", "employees", "employment_contracts",
        "payroll_periods", "payroll_inputs", "payroll_calculations",
        "payroll_regulatory_reports", "payroll_regulatory_report_rows",
    )
    added = []
    # UPDATE(id) is the minimum column privilege for SELECT FOR UPDATE;
    # the fixture does not grant table-wide UPDATE, DELETE or TRUNCATE.
    column_updates = {
        "companies": ("id",),
        "payroll_regulatory_reports": ("id",),
        # c027 locks and seals the input; c026 then reads calculations.
        # Either granted column also satisfies SELECT FOR UPDATE.
        "payroll_inputs": ("history_sealed", "history_epoch"),
    }
    try:
        async with engine.connect() as conn:
            assert await conn.scalar(text("SELECT current_database()")) == runtime.database
            assert await conn.scalar(text("SELECT current_user")) == "erp_user"
            assert await conn.scalar(text("SHOW search_path")) == "public"
        async with owner.begin() as conn:
            assert await conn.scalar(text("SELECT current_database()")) == runtime.database
            assert await conn.scalar(text("SELECT current_user")) == "anastasia"
            for table in tables:
                qualified = "public." + table
                assert await conn.scalar(text(
                    "SELECT pg_get_userbyid(relowner) FROM pg_class WHERE oid=to_regclass(:t)"
                ), {"t": qualified}) == "anastasia"
                for privilege in ("SELECT", "INSERT"):
                    if not await conn.scalar(text(
                        "SELECT has_table_privilege('erp_user', :t, :p)"
                    ), {"t": qualified, "p": privilege}):
                        await conn.execute(text(f"GRANT {privilege} ON TABLE {qualified} TO erp_user"))
                        added.append(("TABLE", qualified, privilege))
                for column in column_updates.get(table, ()):
                    if not await conn.scalar(text(
                        "SELECT has_column_privilege('erp_user', :t, :c, 'UPDATE')"
                    ), {"t": qualified, "c": column}):
                        privilege = f"UPDATE ({column})"
                        await conn.execute(text(f"GRANT {privilege} ON TABLE {qualified} TO erp_user"))
                        added.append(("TABLE", qualified, privilege))
                sequence = await conn.scalar(text("SELECT pg_get_serial_sequence(:t, 'id')"), {"t": qualified})
                if sequence:
                    assert re.fullmatch(r"public\.[a-z_][a-z0-9_]*", sequence)
                    assert await conn.scalar(text(
                        "SELECT pg_get_userbyid(relowner) FROM pg_class WHERE oid=to_regclass(:t)"
                    ), {"t": sequence}) == "anastasia"
                    if not await conn.scalar(text("SELECT has_sequence_privilege('erp_user', :t, 'USAGE')"), {"t": sequence}):
                        await conn.execute(text(f"GRANT USAGE ON SEQUENCE {sequence} TO erp_user"))
                        added.append(("SEQUENCE", sequence, "USAGE"))
        async with engine.connect() as conn:
            for table in tables:
                assert (await conn.execute(text(
                    "SELECT has_table_privilege(current_user,:t,'SELECT'), "
                    "has_table_privilege(current_user,:t,'INSERT'), "
                    "has_table_privilege(current_user,:t,'UPDATE'), "
                    "has_table_privilege(current_user,:t,'DELETE'), "
                    "has_table_privilege(current_user,:t,'TRUNCATE')"
                ), {"t": "public." + table})).one() == (True, True, False, False, False)
                actual_updates = set((await conn.execute(text(
                    "SELECT attname FROM pg_attribute WHERE attrelid=to_regclass(:t) "
                    "AND attnum > 0 AND NOT attisdropped "
                    "AND has_column_privilege(current_user, attrelid, attnum, 'UPDATE')"
                ), {"t": "public." + table})).scalars())
                assert actual_updates == set(column_updates.get(table, ()))
        yield engine
    finally:
        await engine.dispose()
        try:
            if added:
                async with owner.begin() as conn:
                    for kind, qualified, privilege in reversed(added):
                        await conn.execute(text(f"REVOKE {privilege} ON {kind} {qualified} FROM erp_user"))
        finally:
            await owner.dispose()


def source_for(calculation, employee_id, contract_id):
    return {
        "payroll_calculation_id": calculation.id,
        "employee_id": employee_id,
        "employment_contract_id": contract_id,
        "issues": [],
        "gross_amount": Decimal("1000.00"),
        "components": [
            {
                "source_line_id": 1,
                "component": "personal_income_tax",
                "amount": Decimal("180.00"),
            },
            {
                "source_line_id": 2,
                "component": "military_levy",
                "amount": Decimal("50.00"),
            },
        ],
    }


async def test_real_form_writer_two_slices_and_idempotency(
    employee_engine,
    monkeypatch,
):
    # Reuse the already-proven real PostgreSQL payroll seed.
    from test_payroll_regulatory_reporting_postgresql import (
        _seed_payroll,
    )

    async with AsyncSession(
        employee_engine,
        expire_on_commit=False,
    ) as db:
        (
            company,
            actor,
            employee,
            contract,
            period,
            payroll_input,
            calculation,
        ) = await _seed_payroll(db)

        report = PayrollRegulatoryReport(
            company_id=company.id,
            payroll_period_id=period.id,
            report_kind="4df",
            revision=1,
            status="draft",
            created_by=actor.id,
        )
        db.add(report)
        await db.flush()

        source = source_for(
            calculation,
            employee.id,
            contract.id,
        )

        readiness = {
            "company_id": company.id,
            "payroll_period_id": period.id,
            "report_kind": "4df",
            "blocking_issues": [
                "DATED_STATUTORY_FORM_MAPPING_MISSING",
            ],
            "calculation_sources": [source],
        }

        mapping = SimpleNamespace(
            official_reference="TEST_ONLY_UNAPPROVED_MAPPING",
            source_sha256="a" * 64,
        )

        expected_company_id = company.id
        expected_period_id = period.id

        async def fake_readiness(
            db_arg,
            *,
            company_id,
            payroll_period_id,
            report_kind,
        ):
            assert db_arg is db
            assert company_id == expected_company_id
            assert payroll_period_id == expected_period_id
            assert report_kind == "4df"
            return deepcopy(readiness)

        # These references represent test-only review evidence.
        # No official mapping is approved by this fixture.
        monkeypatch.setattr(
            writer,
            "approved_mappings_for",
            lambda kind, start, end: {7: mapping},
        )
        monkeypatch.setattr(
            writer,
            "payroll_regulatory_readiness",
            fake_readiness,
        )

        # The production function imports this verifier internally.
        # Separate real PostgreSQL bridge tests run in the same delivery.
        from app.services import (
            payroll_regulatory_payment_evidence as payment_module,
        )

        expected_employee_id = employee.id

        async def fake_payment_verifier(
            db_arg,
            *,
            company_id,
            reviewed_allocations,
        ):
            assert db_arg is db
            assert company_id == expected_company_id

            payments = set()
            taxes = set()

            for allocation in reviewed_allocations:
                assert allocation["_verified_employee_id"] == expected_employee_id

                payment_ids = allocation["payroll_disbursement_ids"]
                tax_ids = allocation["tax_remittance_line_ids"]

                assert not payments.intersection(payment_ids)
                assert not taxes.intersection(tax_ids)

                payments.update(payment_ids)
                taxes.update(tax_ids)

                allocation["payment_evidence_reference"] = (
                    "test-payment:" +
                    ",".join(map(str, payment_ids))
                )
                allocation["tax_remittance_evidence_reference"] = (
                    "test-tax:" +
                    ",".join(map(str, tax_ids))
                )

        monkeypatch.setattr(
            payment_module,
            "verify_4df_posted_payment_evidence",
            fake_payment_verifier,
        )

        # Persistence-only fixture uses synthetic readiness. Actual source verification
        # is exercised by test_payroll_statutory_provenance_postgresql and real payment E2E.
        from app.services import payroll_regulatory_persisted_source_verifier as provenance
        async def synthetic_provenance(*args, **kwargs):
            return {"verified": True, "statutory_approved": False}
        monkeypatch.setattr(provenance, "verify_persisted_payroll_sources", synthetic_provenance)

        allocations = []

        for number, gross, pit, levy in (
            (1, "600.00", "108.00", "30.00"),
            (2, "400.00", "72.00", "20.00"),
        ):
            allocations.append({
                "payroll_calculation_id": calculation.id,
                "employee_id": employee.id,
                "slice_number": number,
                "slice_count": 2,
                "normative_mapping_id": 7,
                "official_reference": mapping.official_reference,
                "normative_source_sha256": mapping.source_sha256,
                "review_reference": f"TEST-REVIEW-{number}",
                "category_code": f"TEST-CATEGORY-{number}",
                "income_month": date(2026, 10, 1),
                "payment_date": date(2026, 10, 20 + number),
                "accrued_amount": gross,
                "pit_accrued": pit,
                "levy_accrued": levy,
                "paid_amount": gross,
                "pit_remitted": pit,
                "levy_remitted": levy,
                "payroll_disbursement_ids": [100000 + number],
                "tax_remittance_line_ids": [200000 + number],
            })

        rows = await writer.persist_reviewed_form_rows(
            db,
            company_id=company.id,
            payroll_regulatory_report_id=report.id,
            reviewed_allocations=allocations,
        )

        assert len(rows) == 2
        assert [row.row_no for row in rows] == [1, 2]
        assert all(row.id is not None for row in rows)

        ids = [row.id for row in rows]
        originals = [row.payload_json for row in rows]

        # Preserve scalar identifiers before expiring ORM entities.
        # Accessing an expired attribute from AsyncSession may trigger
        # implicit IO outside greenlet_spawn (MissingGreenlet).
        saved_company_id = company.id
        saved_report_id = report.id

        db.expire_all()

        persisted = list((
            await db.scalars(
                select(PayrollRegulatoryReportRow)
                .where(
                    PayrollRegulatoryReportRow.company_id
                    == saved_company_id,
                    PayrollRegulatoryReportRow.payroll_regulatory_report_id
                    == saved_report_id,
                )
                .order_by(PayrollRegulatoryReportRow.row_no)
            )
        ).all())

        assert [row.id for row in persisted] == ids
        assert [row.payload_json for row in persisted] == originals

        print("REAL FORM WRITER TWO-SLICE PERSISTENCE = PASS")

        repeated = await writer.persist_reviewed_form_rows(
            db,
            company_id=saved_company_id,
            payroll_regulatory_report_id=saved_report_id,
            reviewed_allocations=allocations,
        )

        assert [row.id for row in repeated] == ids

        print("REAL FORM WRITER IDEMPOTENCY = PASS")

        tampered = deepcopy(allocations)
        tampered[0]["review_reference"] = "ALTERED-REVIEW"

        with pytest.raises(PayrollRegulatoryReportError):
            await writer.persist_reviewed_form_rows(
                db,
                company_id=saved_company_id,
                payroll_regulatory_report_id=saved_report_id,
                reviewed_allocations=tampered,
            )

        after = list((
            await db.scalars(
                select(PayrollRegulatoryReportRow)
                .where(
                    PayrollRegulatoryReportRow.company_id
                    == saved_company_id,
                    PayrollRegulatoryReportRow.payroll_regulatory_report_id
                    == saved_report_id,
                )
                .order_by(PayrollRegulatoryReportRow.row_no)
            )
        ).all())

        assert [row.payload_json for row in after] == originals

        await db.refresh(report)
        assert report.status == "draft"
        assert report.generated_at is None

        print("REAL FORM WRITER SNAPSHOT REWRITE BLOCKED = PASS")
        print("REAL FORM WRITER DRAFT STATUS = PASS")

        await db.rollback()


async def test_real_history_seal_rejects_mutation(employee_engine):
    """Prove the real history guard rejects UPDATE, not missing ACLs."""
    from sqlalchemy import text
    from sqlalchemy.exc import DBAPIError
    from test_payroll_regulatory_reporting_postgresql import _seed_payroll

    async with AsyncSession(employee_engine, expire_on_commit=False) as db:
        *_, payroll_input, calculation = await _seed_payroll(db)
        input_id = payroll_input.id
        state = await db.execute(text(
            "SELECT history_sealed, history_epoch FROM public.payroll_inputs WHERE id=:id"
        ), {"id": input_id})
        assert state.one() == (True, 1)
        assert await db.scalar(text(
            "SELECT history_creation_xid = pg_current_xact_id() "
            "FROM public.payroll_calculations WHERE id=:id"
        ), {"id": calculation.id})
        await db.commit()
        for column, value in (("history_sealed", "FALSE"), ("history_epoch", "history_epoch + 1")):
            with pytest.raises(DBAPIError) as denied:
                async with db.begin_nested():
                    await db.execute(text(
                        f"UPDATE public.payroll_inputs SET {column}={value} WHERE id=:id"
                    ), {"id": input_id})
            assert denied.value.orig.sqlstate == "23514"
            assert "Historical payroll source is immutable" in str(denied.value)
        assert (await db.execute(text(
            "SELECT history_sealed, history_epoch FROM public.payroll_inputs WHERE id=:id"
        ), {"id": input_id})).one() == (True, 1)

"""Real PostgreSQL generator integration acceptance.

The statutory registry remains unapproved. These tests verify
that real persisted evidence is reconciled and that failed
generation never promotes a draft to generated.
"""

import pytest

from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession

from test_employee_foundation import employee_engine
from test_payroll_regulatory_dated_4df_persistence_postgresql import (
    prepare,
)

from app.models.payroll_regulatory_report import (
    PayrollRegulatoryReport,
    PayrollRegulatoryReportRow,
)

from app.services.payroll_regulatory_dated_4df_service import (
    persist_dated_4df_rows,
)

from app.services.payroll_regulatory_report_service import (
    PayrollRegulatoryReportError,
    generate_payroll_regulatory_report,
)

pytestmark = pytest.mark.asyncio


async def initialize(db, monkeypatch):
    from app.models.payroll import PayrollCalculation
    from app.services import payroll_regulatory_dated_4df_service as dated
    from app.services import payroll_regulatory_readiness_service as readiness
    from app.services import payroll_regulatory_persisted_source_verifier as provenance

    live_verifier = provenance.verify_persisted_payroll_sources
    # The persistence helper replaces validation while constructing synthetic
    # rows. Its verifier must never shadow the generator's independent lookup.
    with monkeypatch.context() as setup_patch:
        company_id, report_id, allocations = await prepare(db, setup_patch)
        fixture_readiness = dated.payroll_regulatory_readiness
        rows = await persist_dated_4df_rows(
            db, company_id=company_id, payroll_regulatory_report_id=report_id,
            reviewed_allocations=allocations,
        )
    assert provenance.verify_persisted_payroll_sources is live_verifier

    async def substituted_revision(session, **scope):
        evidence = await fixture_readiness(session, **scope)
        source, = evidence["calculation_sources"]
        revision = await session.scalar(
            select(PayrollCalculation.revision).where(
                PayrollCalculation.company_id == scope["company_id"],
                PayrollCalculation.id == source["payroll_calculation_id"],
            )
        )
        assert type(revision) is int
        source["revision"] = revision + 1
        return evidence

    monkeypatch.setattr(readiness, "payroll_regulatory_readiness", substituted_revision)
    assert len(rows) == 2

    report = await db.get(
        PayrollRegulatoryReport,
        report_id,
    )

    assert report is not None
    assert report.status == "draft"
    assert report.generated_at is None
    assert report.generated_by is None

    return company_id, report_id


async def assert_not_generated(db, company_id, report_id):
    report = await db.scalar(
        select(PayrollRegulatoryReport).where(
            PayrollRegulatoryReport.company_id == company_id,
            PayrollRegulatoryReport.id == report_id,
        )
    )

    assert report is not None

    await db.refresh(report)

    assert report.status == "draft"
    assert report.generated_at is None
    assert report.generated_by is None


async def test_substituted_revision_rejected_before_normative_gate(
    employee_engine,
    monkeypatch,
):
    async with AsyncSession(
        employee_engine,
        expire_on_commit=False,
    ) as db:
        company_id, report_id = await initialize(
            db, monkeypatch
        )

        with pytest.raises(
            PayrollRegulatoryReportError,
            match="Independent payroll source verification failed: Persisted source identity mismatch: revision",
        ):
            await generate_payroll_regulatory_report(
                db,
                company_id=company_id,
                payroll_regulatory_report_id=report_id,
                generated_by=1,
            )

        await assert_not_generated(
            db, company_id, report_id
        )

        stored = list((
            await db.scalars(
                select(PayrollRegulatoryReportRow).where(
                    PayrollRegulatoryReportRow.company_id
                    == company_id,
                    PayrollRegulatoryReportRow
                        .payroll_regulatory_report_id
                        == report_id,
                )
            )
        ).all())

        assert len(stored) == 2

        await db.rollback()


async def test_substituted_revision_rejected_before_slice_validation(
    employee_engine,
    monkeypatch,
):
    async with AsyncSession(
        employee_engine,
        expire_on_commit=False,
    ) as db:
        company_id, report_id = await initialize(
            db, monkeypatch
        )

        rows = list((
            await db.scalars(
                select(PayrollRegulatoryReportRow)
                .where(
                    PayrollRegulatoryReportRow.company_id
                        == company_id,
                    PayrollRegulatoryReportRow
                        .payroll_regulatory_report_id
                        == report_id,
                )
                .order_by(
                    PayrollRegulatoryReportRow.row_no
                )
            )
        ).all())

        assert len(rows) == 2

        await db.delete(rows[1])
        await db.flush()

        with pytest.raises(
            PayrollRegulatoryReportError,
            match="Independent payroll source verification failed: Persisted source identity mismatch: revision",
        ):
            await generate_payroll_regulatory_report(
                db,
                company_id=company_id,
                payroll_regulatory_report_id=report_id,
                generated_by=1,
            )

        await assert_not_generated(
            db, company_id, report_id
        )

        await db.rollback()


async def test_cross_company_generation_rejected(
    employee_engine,
    monkeypatch,
):
    async with AsyncSession(
        employee_engine,
        expire_on_commit=False,
    ) as db:
        company_id, report_id = await initialize(
            db, monkeypatch
        )

        with pytest.raises(
            PayrollRegulatoryReportError,
            match="not found",
        ):
            await generate_payroll_regulatory_report(
                db,
                company_id=company_id + 1000000,
                payroll_regulatory_report_id=report_id,
                generated_by=1,
            )

        await assert_not_generated(
            db, company_id, report_id
        )

        await db.rollback()

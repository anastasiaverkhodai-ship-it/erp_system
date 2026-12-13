"""Additional branch and migration coverage in an isolated test schema."""
from base64 import b64decode
import json
import os
from uuid import uuid4
import xml.etree.ElementTree as ET

from alembic.migration import MigrationContext
from alembic.operations import Operations
import pytest
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from app.services.payroll_annex_retention import load, reconcile, retain
from app.services.payroll_regulatory_draft_archive import create_draft_archive
from test_payroll_annex_retention_postgresql import (
    employee_engine, tax_engine, psp_engine, artifact_engine, annex_engine, count,
    draft_case, prepare, still_draft,
)
from test_payroll_regulatory_form_fields import row
from test_payroll_tax_policy_corrections_postgresql import _migration


pytestmark = [pytest.mark.asyncio, pytest.mark.skipif(
    os.environ.get("RUN_POSTGRES_E2E") != "1", reason="Disposable PostgreSQL required")]


async def test_history_blocks_alembic_downgrade_and_is_readable_after_failure(annex_engine):
    migration = _migration("p13annex261213_annex_archives.py")

    def rollback(sync):
        with Operations.context(MigrationContext.configure(sync)):
            migration.downgrade()

    async with AsyncSession(annex_engine, expire_on_commit=False) as db:
        report, args, preview, command = await prepare(db, "d6", "successor")
        saved = await retain(db, **command, **args)
        await db.commit()
        assert (await db.scalar(text("SELECT current_schema()"))).startswith("test_employee_")
        with pytest.raises(DBAPIError, match="Cannot remove annex archive history") as caught:
            async with db.begin_nested():
                await (await db.connection()).run_sync(rollback)
        assert caught.value.orig.sqlstate == "23514"
        assert await count(db) == 1
        verified = await load(db, company_id=args["company_id"], report_id=report.id)
        assert verified.id == saved.id and verified.content == preview.content
        assert await reconcile(db, archive_id=saved.id, trusted_sha256=preview.archive_sha256, **args)
        await still_draft(db, report)


@pytest.mark.parametrize("kind", ["d1", "d5"])
async def test_archive_preserves_conditional_cells_and_omissions(annex_engine, kind):
    if kind == "d1":
        salary = dict(row(kind), income_month=9, gross_accrued="4000.00", usc_base="4000.00",
                      usc_accrued="880.00", employment_days=30, unpaid_leave_days=2, special_service=1)
        sick = dict(row(kind), income_month=9, insured_category="29", gross_accrued="1000.00",
                    usc_base="1000.00", usc_accrued="220.00", sick_days=3)
        difference = dict(row(kind), income_month=9, minimum_base_difference="3647.00",
                          accrual_type=13, usc_accrued="802.34")
        del difference["gross_accrued"], difference["usc_base"]
        maternity = dict(row(kind), income_month=9, insured_identity="0012345679",
                         insured_category="42", employment_days=30, maternity_days=30)
        rows = [salary, sick, difference, maternity]
        expected = {"T1RXXXXG12[@ROWNUM='2']": "3", "T1RXXXXG15[@ROWNUM='4']": "30",
                    "T1RXXXXG16[@ROWNUM='3']": None, "T1RXXXXG17[@ROWNUM='3']": None,
                    "R01G16": "15000.00", "R01G18": "3647.00", "R01G20": "4102.34"}
    else:
        rows = [dict(person_category=3, event_start="2026-09-11", event_document="SYNTHETIC civil contract",
                     citizenship=1, first_name="Тест", insured_identity="0012345678",
                     civil_contract_with_employee=0, transfer=0)]
        expected = {"T1RXXXXG6": "0", "T1RXXXXG7": "3", "T1RXXXXG11": None, "T1RXXXXG19S": None}
    async with AsyncSession(annex_engine, expire_on_commit=False) as db:
        report, args = await draft_case(db, kind, rows)
        preview = await create_draft_archive(db, **args)
        await retain(db, actor_id=report.created_by, request_key=str(uuid4()),
                     expected_archive_sha256=preview.archive_sha256, **args)
        await db.commit()
        saved = await load(db, company_id=args["company_id"], report_id=report.id)
        assert saved.content == preview.content
        body = ET.fromstring(b64decode(json.loads(saved.content)["xml_base64"])).find("DECLARBODY")
        for selector, value in expected.items():
            elements = body.findall(selector)
            assert [element.text for element in elements] == ([] if value is None else [value])
        await still_draft(db, report)

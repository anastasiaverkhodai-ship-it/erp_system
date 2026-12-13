"""Additional acceptance probe for the frozen release, outside the HR test inventory.

Run explicitly with pytest in an empty private PostgreSQL cluster only.
Use the release's normal test fixtures and application role.
"""
import csv
from copy import deepcopy
from datetime import date
from decimal import Decimal
from hashlib import sha256
import os
from pathlib import Path
import re
from types import SimpleNamespace
import xml.etree.ElementTree as ET

import pytest
from sqlalchemy import insert, select, text
from sqlalchemy.engine import make_url
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.payroll_regulatory_artifact import PayrollRegulatoryArtifact as Artifact
from app.services.payroll_disbursement_service import reverse_payroll_disbursement_journal
from app.services.payroll_regulatory_artifact_service import (
    RegulatoryArtifactError, read_regulatory_artifact, verify_retained_artifact,
)
from app.services.payroll_tax_policy_correction_source import source_hash
from test_payroll_regulatory_artifact_postgresql import (
    employee_engine, tax_engine, psp_engine, artifact_engine, _install_guard_migration,
    setup, report, request, persist,
)


def isolated_target():
    url = make_url(os.environ.get("DATABASE_URL", "postgresql://"))
    return (os.getenv("RUN_POSTGRES_E2E") == "1" and url.username == "erp_user"
            and not url.host and re.fullmatch("erp_r3_copy_[0-9a-f]{16}", url.database or "")
            and url.query.get("host") == os.getenv("ERP_TEST_ADMIN_SOCKET")
            and Path(url.query.get("host", "")).name.startswith("p13cluster_"))


pytestmark = [pytest.mark.asyncio, pytest.mark.skipif(
    not isolated_target(), reason="Private disposable PostgreSQL socket required")]


def seal(row, tree):
    altered = deepcopy(row)
    xml = ET.tostring(tree, encoding="utf-8", xml_declaration=True)
    altered["xml_bytes"] = xml
    altered["xml_sha256"] = altered["manifest"]["xml_sha256"] = sha256(xml).hexdigest()
    altered["manifest"]["render"]["document_sha256"] = altered["xml_sha256"]
    altered["artifact_sha256"] = source_hash(altered["manifest"])
    return altered


def probes(kind):
    path = Path(__file__).resolve().parents[1] / "field_checks/fields.csv"
    with path.open(encoding="utf-8-sig", newline="") as stream:
        tags = {row["review_id"].split(":")[-1] for row in csv.DictReader(stream)
                if row["review_id"].startswith("4df:") and row["negative_scope"].startswith("MULTIPLE_")}
    assert len(tags) == 34
    special = {"HZ": "original", "HZU": "correction", "T1RXXXXG06D": "hire",
               "T1RXXXXG07D": "hire"}
    return sorted(t for t in tags if special.get(t, "new") == kind)


def change(row, tag, mode):
    tree = ET.fromstring(row["xml_bytes"])
    body = tree.find("DECLARBODY")
    cell = body.find(tag)
    if mode == "kopeck":
        cell.text = format(Decimal(cell.text) + Decimal("0.01"), ".2f")
    elif tag == "T1RXXXXG07D":
        assert cell is None
        hire = body.find("T1RXXXXG06D")
        assert hire.text == "01092026"
        extra = ET.Element(tag, hire.attrib)
        extra.text = "29092026"
        body.insert(list(body).index(hire) + 1, extra)
    else:
        assert cell is not None and cell.text is not None, tag
        body.remove(cell)
    candidate = seal(row, tree)
    assert candidate["xml_sha256"] != row["xml_sha256"]
    assert candidate["source_sha256"] == row["source_sha256"]
    return candidate


@pytest.mark.parametrize("kind", ["original", "hire", "new", "correction"])
async def test_retained_cell_replay(artifact_engine, kind):
    async with AsyncSession(artifact_engine) as db:
        dbname, role, listens = (await db.execute(text(
            "SELECT current_database(), current_user, current_setting('listen_addresses')"))).one()
        assert dbname == make_url(os.environ["DATABASE_URL"]).database
        assert role == "erp_user" and listens == ""
    for filename in ("p13xmlmeta261212_internal_xml_metadata.py", "p13xmlsrc261212_retained_4df_source.py"):
        await _install_guard_migration(artifact_engine, filename)
    async with AsyncSession(artifact_engine, expire_on_commit=False) as db:
        case = await setup(db, paid=True, combined=kind != "hire", peer_hire=kind == "hire")
        company = case.company.id
        args = {}
        if kind in {"new", "correction"}:
            previous = await persist(db, case)
            await db.commit()
            for payment in case.payments:
                await reverse_payroll_disbursement_journal(db, company_id=company,
                    payroll_disbursement_id=payment.id, reversal_date=date(2026, 9, 30),
                    reversed_by=case.creator.id)
            await db.commit()
            new_report = await report(db, case)
            data = request(case, key="SYNTHETIC-replay-" + kind, previous=previous["id"], document_type=kind)
            payload = data.model_dump()
            payload["header"].update(accountant_identity="0123456789", accountant_name="SYNTHETIC accountant")
            args = dict(report_id=new_report.id, data=type(data).model_validate(payload))
        ids = select(Artifact.id).where(Artifact.company_id == company).order_by(Artifact.id)
        initial = list(await db.scalars(ids))
        async with db.begin_nested() as trial:
            saved = await persist(db, case, **args)
            columns = [c for c in Artifact.__table__.columns if c.name not in {"id", "created_at"}]
            row = dict((await db.execute(select(*columns).where(Artifact.id == saved["id"]))).mappings().one())
            await trial.rollback()
        # Positive control uses exactly the serialization and insertion path under test.
        clean = seal(row, ET.fromstring(row["xml_bytes"]))
        verify_retained_artifact(SimpleNamespace(**clean))
        async with db.begin_nested() as trial:
            await db.execute(insert(Artifact.__table__).values(**clean))
            await trial.rollback()
        for tag in probes(kind):
            modes = ("omit", "kopeck") if tag.startswith("R01G") else (
                "insert" if tag == "T1RXXXXG07D" else "omit",)
            for mode in modes:
                suspect = change(row, tag, mode)
                with pytest.raises(RegulatoryArtifactError):
                    verify_retained_artifact(SimpleNamespace(**suspect))
                with pytest.raises(DBAPIError) as rejected:
                    async with db.begin_nested():
                        await db.execute(insert(Artifact.__table__).values(**suspect))
                code = rejected.value.orig.sqlstate
                if tag.startswith("R01G") and mode == "omit":
                    # erp_regxml_cell returns an empty string for a missing cell.
                    # PostgreSQL rejects the cast before the arithmetic comparison.
                    assert code == "22P02" and 'type numeric: ""' in str(rejected.value.orig), tag
                elif mode == "kopeck":
                    assert code == "P0001" and "XML physical total" in str(rejected.value.orig), tag
                else:
                    assert code in {"23514", "P0001"}, tag
                assert list(await db.scalars(ids)) == initial
                print("REJECTED_CELL", kind, tag, mode, code)
        final = await persist(db, case, **args)
        assert not final["regulator_accepted"] and final["official_generation"] == "BLOCKED"
        await db.commit()
    async with AsyncSession(artifact_engine) as db:
        reread = await read_regulatory_artifact(db, company_id=company, artifact_id=final["id"])
        assert bytes(reread.xml_bytes) == bytes(row["xml_bytes"])
        assert list(await db.scalars(ids)) == initial + [final["id"]]

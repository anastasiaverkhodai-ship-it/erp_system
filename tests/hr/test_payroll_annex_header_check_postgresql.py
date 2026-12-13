"""Synthetic external extracts. No company credentials, decisions or signing keys."""
from base64 import b64encode
from copy import deepcopy
from hashlib import sha256
import json
import os
from unittest.mock import patch

from httpx import ASGITransport, AsyncClient
import pytest
from sqlalchemy.ext.asyncio import async_sessionmaker

from app.core.database import get_db
from app.main import app
from app.services.payroll_annex_header_check import HeaderCheck, compare_header
from app.services.payroll_annex_retention import retain
from test_payroll_annex_api_postgresql import account
from test_payroll_annex_retention_postgresql import (
    employee_engine, tax_engine, psp_engine, artifact_engine, annex_engine, prepare, still_draft,
)
from test_payroll_regulatory_artifact_postgresql import setup, persist


pytestmark = [pytest.mark.asyncio, pytest.mark.skipif(
    os.environ.get("RUN_POSTGRES_E2E") != "1", reason="Disposable PostgreSQL required")]


def evidence(raw):
    return dict(reference="SYNTHETIC source", sha256=sha256(raw).hexdigest(),
                content_base64=b64encode(raw).decode("ascii"))


def package(digest, record, documents):
    return dict(trusted_sha256=digest, extract=evidence(json.dumps(record).encode()), documents=documents)


async def archive(db, kind, mode):
    if kind == "4df":
        case = await setup(db)
        report = case.report
        result = await persist(db, case)
        digest, day = result["artifact_sha256"], "2026-10-19"
    else:
        report, args, preview, command = await prepare(db, kind, mode)
        row = await retain(db, **command, **args)
        digest, day = row.archive_sha256, args["declaration"]["filing_date"]
    await db.commit()
    combined = evidence(b"SYNTHETIC company, filing register and appointment order")
    docs = [combined]
    director = dict(role="director", name="SYNTHETIC supplied signatory" if kind == "4df" else "SYNTHETIC director",
                    identity="0012345678", company_tax_number="98765432", forms=[kind],
                    valid_from=day, valid_through=day, checked_through=day, revoked_from=None,
                    document_sha256=combined["sha256"])
    record = dict(version="erp.annex.header.v1", company_id=report.company_id, report_id=report.id,
                  kind=kind, document_type="correction" if mode == "successor" else mode,
                  reporting_month="2026-09", filing_date=day,
                  company_tax_number="98765432", company_name="SYNTHETIC <Company> & «Native XML»",
                  header_documents=[combined["sha256"]], tax_office_code="2601",
                  document_number=1 if mode == "original" else 2, director=director, accountant=None,
                  director_only=kind == "4df")
    if mode == "successor":
        record.update(predecessor_tax_number="12345678")
    if kind == "4df":
        record.update(report_number=1, territorial_code="UA80000000000093317", employment_count=1,
                      civil_contract_count=0)
    else:
        docs.append(evidence(b"SYNTHETIC accountant appointment"))
        record["accountant"] = dict(director, role="accountant", identity="0012345679",
                                    name="SYNTHETIC accountant", document_sha256=docs[-1]["sha256"],
                                    valid_from="2025-03-01", valid_through=None, revoked_from="2026-11-01")
    return report, digest, record, docs


@pytest.mark.parametrize("kind,mode", [
    ("4df", "original"), ("d1", "original"), ("d5", "new"), ("d6", "successor"), ("d1", "correction")])
async def test_retained_header_vs_external_files_and_authority_dates(annex_engine, kind, mode):
    sessions = async_sessionmaker(annex_engine, expire_on_commit=False)
    async with sessions() as db:
        report, digest, record, docs = await archive(db, kind, mode)
        scope = dict(company_id=report.company_id, report_id=report.id)

        async def check(data):
            return await compare_header(db, **scope, data=HeaderCheck.model_validate(data))

        payload = package(digest, record, docs)
        matched = await check(payload)
        assert matched["status"] == "HEADER_SOURCE_MATCH"
        assert not any(matched[key] for key in ("issuer_authenticated", "signatory_authority_verified",
                                                "statutory_mapping_approved", "regulator_accepted"))
        assert matched["official_generation"] == "BLOCKED"
        assert matched == await check(dict(payload, documents=docs[::-1]))
        assert (await check(package(digest, dict(record, director=dict(
            record["director"], valid_through=None)), docs)))["comparison_sha256"] != matched["comparison_sha256"]

        negatives = [dict(payload, trusted_sha256="0" * 64), dict(payload, documents=docs + docs[:1]),
                     dict(payload, documents=[evidence(b"not the referenced source")]),
                     dict(payload, extract=evidence(b'{"kind":"d5","kind":"d6"}'))]
        changed = dict(company_id=report.company_id + 1, report_id=report.id + 1, company_name="Other",
                       tax_office_code="0801", document_number=3, reporting_month="2026-10",
                       filing_date="2026-10-01", director_only=not record["director_only"],
                       document_type="new" if mode == "original" else "original")
        if kind == "4df":
            changed.update(employment_count=2, civil_contract_count=1, territorial_code="UA80000000000093318",
                           report_number=2)
        else:
            changed.update(accountant=None, predecessor_tax_number="55555555", branch_code="880")
            negatives.append(package(digest, dict(record, accountant=None, director_only=True), docs[:1]))
            negatives.append(package(digest, dict(record, accountant=dict(
                record["accountant"], revoked_from=record["filing_date"])), docs))
        negatives.extend(package(digest, dict(record, **{key: val}), docs) for key, val in changed.items())
        for key, value in dict(valid_from="2026-11-01", valid_through="2026-10-01", checked_through="2026-10-01",
                               revoked_from=record["filing_date"], company_tax_number="12345678",
                               role="accountant", forms=["d5" if kind != "d5" else "d6"],
                               identity="0012345679", name="Other").items():
            negatives.append(package(digest, dict(record, director=dict(record["director"], **{key: value})), docs))
        for bad in negatives:
            with pytest.raises(ValueError):
                await check(bad)
        assert await check(payload) == matched
        await still_draft(db, report)
    async with sessions() as db:
        assert await compare_header(db, **scope, data=HeaderCheck.model_validate(payload)) == matched


@pytest.mark.parametrize("kind", ["d1", "4df"])
async def test_check_api_is_scoped_private_and_read_only(annex_engine, kind):
    sessions = async_sessionmaker(annex_engine, expire_on_commit=False)
    async with sessions() as db:
        report, digest, record, docs = await archive(db, kind, "original")
        cid, rid = report.company_id, report.id
        _, writer = await account(db, "employees.manage", {cid: True})
        _, reader = await account(db, "employees.read", {cid: True})
        await db.commit()

    async def session():
        async with sessions() as db:
            yield db

    url = f"/api/v1/companies/{cid}/payroll-regulatory-reports/{rid}/annex-archive/header-check"
    data = package(digest, record, docs)
    broken = deepcopy(data)
    broken["documents"][0]["sha256"] = "0" * 64
    with patch.dict(app.dependency_overrides, {get_db: session}, clear=True):
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as api:
            for status, headers, body in [(401, {}, data), (403, reader, data),
                    (422, writer, dict(data, untrusted="SYNTHETIC")), (409, writer, broken), (200, writer, data)]:
                result = await api.post(url, headers=headers, json=body)
                assert result.status_code == status, result.text
                assert not any(s in result.text for s in ("SYNTHETIC", "0012345678", "content_base64",
                                                           data["extract"]["content_base64"]))
            assert result.headers["cache-control"] == "no-store"
            assert result.json()["status"] == "HEADER_SOURCE_MATCH"
    async with sessions() as db:
        await still_draft(db, await db.get(type(report), rid))

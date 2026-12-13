"""Synthetic, disposable PostgreSQL. Real JWT, XSD and portable movement packet."""
from base64 import b64decode, b64encode
from copy import deepcopy
from hashlib import sha256
import json
import os
from unittest.mock import patch
import xml.etree.ElementTree as ET

from httpx import ASGITransport, AsyncClient
import pytest
from sqlalchemy.ext.asyncio import async_sessionmaker

from app.core.database import get_db
from app.main import app
from app.services.payroll_regulatory_form_document import build_original_form_preview
from test_payroll_annex_api_postgresql import account, wire
from test_payroll_annex_retention_postgresql import (
    employee_engine, tax_engine, psp_engine, artifact_engine, annex_engine, count, draft_case, still_draft,
)
from test_payroll_regulatory_draft_replacement_postgresql import comparison, inputs


pytestmark = [pytest.mark.asyncio, pytest.mark.skipif(
    os.environ.get("RUN_POSTGRES_E2E") != "1", reason="Disposable PostgreSQL required")]


def _file(raw, reference):
    return dict(reference=reference, sha256=sha256(raw).hexdigest(),
                content_base64=b64encode(raw).decode("ascii"))


def _sources(kind, mode, action, args):
    data = comparison(kind, mode, args)
    previous = build_original_form_preview(kind, **data["original"])
    before = data["original"]["rows"]
    revised = [before[1], dict(before[0], insured_identity="0012345680"), before[0]] if action == "add" else []
    return wire(dict(data, rows=revised, action=action,
                     original_xml=_file(previous["xml"], "PRIVATE source original")))


@pytest.mark.parametrize("kind,mode", [("d1", "new"), ("d5", "correction"), ("d6", "successor")])
@pytest.mark.parametrize("action", ["add", "remove"])
async def test_movement_packet_api_is_reproducible_confidential_and_read_only(annex_engine, kind, mode, action):
    sessions = async_sessionmaker(annex_engine, expire_on_commit=False)
    async with sessions() as db:
        report, args = await draft_case(db, kind, inputs(kind))
        cid, rid = report.company_id, report.id
        _, writer = await account(db, "employees.manage", {cid: True})
        _, reader = await account(db, "employees.read", {cid: True})
        _, suspended = await account(db, "employees.manage", {cid: False})
        await db.commit()
        assert await count(db) == 0

    async def session():
        async with sessions() as db:
            yield db

    sources = _sources(kind, mode, action, args)
    request = dict(sources=sources)
    base = f"/api/v1/companies/{cid}/payroll-regulatory-reports/{rid}/annex-archive"
    start, check = base + "/movement/preview", base + "/movement/reconcile"

    with patch.dict(app.dependency_overrides, {get_db: session}, clear=True):
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as api:

            async def post(url, body, status, headers=writer):
                response = await api.post(url, headers=headers, json=body)
                assert response.status_code == status, (status, response.status_code)
                for text in ("PRIVATE", "SYNTHETIC", "0012345678", sources["receipt"]["content_base64"],
                             sources["original_xml"]["content_base64"]):
                    assert text not in response.text
                if status != 200:
                    assert "content_base64" not in response.text
                    return
                assert response.headers["cache-control"] == "no-store"
                assert response.headers["x-erp-filing-status"] == "BLOCKED"
                result = response.json()
                assert result["official_generation"] == "BLOCKED"
                assert all(result[key] is False for key in (
                    "regulator_accepted", "issuer_authenticated", "statutory_mapping_approved"))
                assert result["draft_scope"]["company_id"] == cid and result["draft_scope"]["report_id"] == rid
                return result

            await post(start, request, 401, {})
            await post(start, request, 403, reader)
            await post(start, request, 403, suspended)
            await post(start, dict(sources=dict(sources, company_id=cid)), 422)
            await post(start, dict(sources=dict(sources, receipt=None)), 422)
            await post(start, dict(sources=dict(sources, original_xml=dict(
                sources["original_xml"], content_base64="PRIVATE-INVALID-BASE64"))), 409)
            await post(start, dict(sources=dict(sources, action="replace")), 422)
            await post(start, dict(sources=dict(sources, rows=[dict(
                sources["original"]["rows"][0], correction_marker=1)])), 409)
            await post(start.replace(f"/{rid}/annex", f"/{rid + 100000}/annex"), request, 409)
            # Changing both XML and receipt metadata still cannot override the original row set.
            altered = _file(b"<PRIVATE/>", "PRIVATE different original")
            await post(start, dict(sources=dict(sources, original_xml=altered, receipt=dict(
                sources["receipt"], document_sha256=altered["sha256"]))), 409)
            if mode == "successor":
                await post(start, dict(sources=dict(sources, succession=None)), 409)

            result = await post(start, request, 200)
            assert result["status"] == "MOVEMENT_INTERNAL_PREVIEW"
            assert result == await post(start, request, 200)
            archive = result["archive"]
            content = b64decode(archive["content_base64"], validate=True)
            assert sha256(content).hexdigest() == result["archive_sha256"] == archive["sha256"]
            packet = json.loads(content)
            assert packet["schema"] == "payroll-internal-annex-movement-v1"
            assert result["comparison_sha256"] == packet["comparison_sha256"] != archive["sha256"]
            assert packet["preview"]["status"] == "INTERNAL_CANDIDATE_NOT_FOR_FILING"
            assert packet["preview"]["official_generation"] == "BLOCKED"
            assert packet["preview"]["source_proof"]["original_sha256"] == sources["original_xml"]["sha256"]
            assert b"PRIVATE" not in content and b"SYNTHETIC" not in content
            for key in ("receipt", "deadline", "succession", "original_xml"):
                if sources.get(key):
                    assert sources[key]["content_base64"].encode() not in content
            xml = b64decode(packet["xml_base64"], validate=True)
            assert sha256(xml).hexdigest() == packet["preview"]["document_sha256"] == result["xml_sha256"]
            body = ET.fromstring(xml).find("DECLARBODY")
            assert body.findtext("HZN" if mode == "new" else "HZU") == "1"
            marker = {"d1": "25", "d5": "20", "d6": "17"}[kind]
            assert [x.text for x in body.findall("T1RXXXXG" + marker)] == (
                ["0"] if action == "add" else ["1", "1"])
            if kind == "d1":
                assert packet["preview"]["signed_reconciliation"]["usc_accrued"] == (
                    "2200.00" if action == "add" else "-4400.00")

            replay = dict(sources=deepcopy(sources), trusted_sha256=result["archive_sha256"], archive=archive)
            await post(check, replay, 401, {})
            await post(check, replay, 403, reader)
            await post(check, dict(request, archive=archive), 422)
            await post(check, dict(replay, trusted_sha256="0" * 64), 409)
            await post(check, dict(replay, archive=dict(archive, reference="PRIVATE")), 409)
            await post(check, dict(replay, archive=dict(archive, content_base64=b64encode(
                content + b" ").decode("ascii"))), 409)
            await post(check, dict(replay, sources=dict(sources, original_xml=dict(
                sources["original_xml"], reference="PRIVATE substituted record"))), 409)
            await post(check, dict(replay, sources=dict(sources, receipt=dict(
                sources["receipt"], reference="PRIVATE another receipt"))), 409)
            # Even a new external fingerprint cannot turn a changed packet into a match.
            changed = dict(packet, preview=dict(packet["preview"], regulator_accepted=True))
            for forged in (content + b" ", json.dumps(changed, sort_keys=True, separators=(",", ":")).encode()):
                replacement = _file(forged, archive["reference"])
                await post(check, dict(replay, archive=replacement, trusted_sha256=replacement["sha256"]), 409)

            matched = await post(check, replay, 200)
            assert matched["matched"] is True and matched["status"] == "MOVEMENT_ARCHIVE_MATCH"
            assert matched["comparison_sha256"] == result["comparison_sha256"]
            assert "archive" not in matched and matched["archive_sha256"] == result["archive_sha256"]
            assert (await api.get(base, headers=reader)).status_code == 404

    async with sessions() as db:
        assert await count(db) == 0
        await still_draft(db, await db.get(type(report), rid))

"""Reproduce synthetic prior versions with real PostgreSQL, permissions, XSD and receipts."""
from base64 import b64decode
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
from app.models.company import Company
from app.services.payroll_regulatory_draft_replacement import draft_replacement_preview
from app.services.payroll_regulatory_form_document import build_original_form_preview
from test_payroll_annex_api_postgresql import account, wire
from test_payroll_annex_movement_archive_postgresql import _file
from test_payroll_annex_retention_postgresql import (
    employee_engine, tax_engine, psp_engine, artifact_engine, annex_engine, count, draft_case, still_draft,
)
from test_payroll_regulatory_draft_replacement_postgresql import comparison, inputs


pytestmark = [pytest.mark.asyncio, pytest.mark.skipif(
    os.environ.get("RUN_POSTGRES_E2E") != "1", reason="Disposable PostgreSQL required")]


def _request(history, proposal):
    register = json.loads(json.dumps(history))
    for key in ("original_xml", "receipt", "deadline"):
        del register[key]["content_base64"]
    for entry in register["steps"]:
        for key in ("document", "receipt"):
            del entry[key]["content_base64"]
    digest = sha256(json.dumps(register, sort_keys=True, ensure_ascii=False,
                               separators=(",", ":"), allow_nan=False).encode("utf-8")).hexdigest()
    return dict(history=history, trusted_history_sha256=digest, proposal=proposal)


def _append(history, change, xml, company, received):
    receipt = _file(b"TEST receipt " + xml["sha256"].encode("ascii"), "PRIVATE receipt")
    receipt.update(document_sha256=xml["sha256"], received_on=received)
    step = deepcopy(change)
    step["header"] = dict(step.pop("declaration"), **company)
    history["steps"].append(dict(step, receipt=receipt, document=xml))


@pytest.mark.parametrize("kind", ["d1", "d5", "d6"])
async def test_history_sequential_replacement_removal_reintroduction_and_integrity(annex_engine, kind):
    sessions = async_sessionmaker(annex_engine, expire_on_commit=False)
    async with sessions() as db:
        report, args = await draft_case(db, kind, inputs(kind))
        cid, rid = report.company_id, report.id
        employer = await db.get(Company, cid)
        company = dict(company_name=employer.name, company_tax_number=employer.edrpou)
        _, writer = await account(db, "employees.manage", {cid: True})
        _, reader = await account(db, "employees.read", {cid: True})
        _, inactive = await account(db, "employees.manage", {cid: False})
        await db.commit()
        base = comparison(kind, "new", args)
        base.update(document_number=2, declaration=dict(args["declaration"], filing_date="2026-10-14"))
        independent = await draft_replacement_preview(db, **base)
        assert await count(db) == 0

    async def session():
        async with sessions() as db:
            yield db

    original = build_original_form_preview(kind, **base["original"])
    source = wire(base)
    history = dict(kind=kind, original=source["original"], receipt=source["receipt"],
                   deadline=source["deadline"], original_xml=_file(original["xml"], "PRIVATE origin"), steps=[])
    change = dict(action="replace", parent_sha256=original["document_sha256"],
                  **{k: source[k] for k in ("report_type", "tax_office_code", "document_number", "declaration", "rows")})
    path = f"/api/v1/companies/{cid}/payroll-regulatory-reports/{rid}/annex-archive/history/"
    with patch.dict(app.dependency_overrides, {get_db: session}, clear=True):
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as api:

            async def post(payload, status=200, headers=writer, action="preview"):
                response = await api.post(path + action, json=payload, headers=headers)
                assert response.status_code == status, (status, response.status_code)
                for marker in ("PRIVATE", "SYNTHETIC", "0012345678", history["receipt"]["content_base64"]):
                    assert marker not in response.text
                if status != 200:
                    assert "content_base64" not in response.text
                    return
                result = response.json()
                assert response.headers["cache-control"] == "no-store"
                assert response.headers["x-erp-filing-status"] == result["official_generation"] == "BLOCKED"
                assert result["structure_valid"] is True
                for key in ("statutory_mapping_approved", "regulator_accepted", "issuer_authenticated",
                            "history_completeness_verified"):
                    assert result[key] is False
                return result

            initial = _request(history, change)
            await post(initial, 401, {})
            await post(initial, 403, reader)
            await post(initial, 403, inactive)
            await post(dict(initial, approved=True), 422)
            await post(dict(initial, trusted_history_sha256="0" * 64), 409)
            first = await post(initial)
            assert first["original_positions"] == first["revised_positions"] == [2]
            assert b64decode(first["candidate_xml"]["content_base64"]) == independent["xml"]
            _append(history, change, first["candidate_xml"], company, "2026-10-15")

            removal = dict(change, parent_sha256=first["document_sha256"], action="remove", rows=[],
                           declaration=dict(args["declaration"], filing_date="2026-10-17" if kind == "d1" else "2026-10-23"),
                           document_number=3, report_type="new" if kind == "d1" else "correction")
            await post(_request(history, dict(removal, parent_sha256=original["document_sha256"])), 409)
            await post(_request(history, dict(removal, rows=source["original"]["rows"])), 409)
            second = await post(_request(history, removal))
            xml = ET.fromstring(b64decode(second["candidate_xml"]["content_base64"]))
            assert "Помилка" not in "".join(xml.itertext())
            assert second["original_count"] == 2 and second["revised_count"] == 0
            if kind == "d1":
                assert second["signed_reconciliation"]["usc_accrued"] == "-4400.00"
            _append(history, removal, second["candidate_xml"], company,
                    "2026-10-18" if kind == "d1" else "2026-10-24")
            addition = dict(removal, parent_sha256=second["document_sha256"], action="add", rows=source["rows"][:1],
                            document_number=4, declaration=dict(
                                args["declaration"], filing_date="2026-10-20" if kind == "d1" else "2026-10-26"))
            request = _request(history, addition)
            result = await post(request)
            assert [v["effective_count"] for v in result["history"]] == [2, 0]
            assert result["original_count"] == 0 and result["revised_count"] == 1
            if kind == "d1":
                assert result["signed_reconciliation"]["usc_accrued"] == "2200.00"
            replay = dict(request, trusted_result_sha256=result["result_sha256"], candidate_xml=result["candidate_xml"])
            matched = await post(replay, action="reconcile")
            assert matched["matched"] is True and "candidate_xml" not in matched
            await post(dict(replay, trusted_result_sha256="0" * 64), 409, action="reconcile")
            await post(dict(replay, candidate_xml=first["candidate_xml"]), 409, action="reconcile")
            await post(_request(history, dict(addition, rows=[dict(source["rows"][0], correction_marker=0)])), 409)
            await post(_request(history, dict(addition, rows=source["rows"] * 2)), 409)
            await post(_request(history, dict(addition, report_type="correction" if kind == "d1" else "new")), 409)
            await post(_request(history, dict(addition, action="amounts")), 409)
            if kind == "d1":
                await post(_request(history, dict(addition, report_type="correction",
                    declaration=dict(args["declaration"], filing_date="2026-10-26"))), 409)

            steps = history["steps"]
            for invalid in ([], steps[:1], steps[1:], steps[::-1], [steps[0]] + steps):
                await post(_request(dict(history, steps=invalid), addition), 409)
            for problem in ("late", "early", "wrong-company", "wrong-document", "reused", "source", "edited"):
                bad = deepcopy(history)
                one, two = bad["steps"]
                if problem == "late":
                    one["receipt"]["received_on"] = "2026-10-25"
                elif problem == "early":
                    two["receipt"]["received_on"] = "2026-10-16"
                elif problem == "wrong-company":
                    one["header"]["company_tax_number"] = "12345678"
                elif problem == "wrong-document":
                    two["receipt"]["document_sha256"] = first["document_sha256"]
                elif problem == "reused":
                    two["receipt"] = dict(one["receipt"], document_sha256=second["document_sha256"],
                                          received_on=two["receipt"]["received_on"])
                elif problem == "source":
                    one["rows"][0]["first_name"] = "Підміна"
                else:
                    two["document"] = _file(b"altered", "PRIVATE")
                    two["receipt"]["document_sha256"] = two["document"]["sha256"]
                await post(_request(bad, addition), 409)
            bad = deepcopy(history)
            bad["steps"][0]["receipt"]["reference"] = "PRIVATE substitution"
            await post(dict(request, history=bad), 409)
            await post(dict(replay, **_request(bad, addition)), 409, action="reconcile")

    async with sessions() as db:
        assert await count(db) == 0
        await still_draft(db, await db.get(type(report), rid))


@pytest.mark.parametrize("direction,base_amount,usc,sign", [
    ("2", "10100.00", "2222.00", ""), ("3", "9900.00", "2178.00", "-"),
])
async def test_late_d1_details_then_amounts_then_reversal(annex_engine, direction, base_amount, usc, sign):
    from app.services.payroll_annex_history import HistoryPreview, HistoryReplay, compare_history
    from app.services.payroll_regulatory_form_fields import FormFieldError

    sessions = async_sessionmaker(annex_engine, expire_on_commit=False)
    async with sessions() as db:
        report, args = await draft_case(db, "d1", inputs("d1"))
        scope = dict(company_id=report.company_id, report_id=report.id)
        employer = await db.get(Company, report.company_id)
        company = dict(company_name=employer.name, company_tax_number=employer.edrpou)
        data = comparison("d1", "correction", args)
        first = await draft_replacement_preview(db, **data)
        original = build_original_form_preview("d1", **data["original"])
        source = wire(data)
        history = dict(kind="d1", original=source["original"], receipt=source["receipt"],
                       deadline=source["deadline"], original_xml=_file(original["xml"], "PRIVATE origin"), steps=[])
        details = dict(document_number=2, action="replace", parent_sha256=original["document_sha256"],
                       **{k: source[k] for k in ("report_type", "tax_office_code", "declaration", "rows")})
        _append(history, details, _file(first["xml"], "PRIVATE accepted details"), company, "2026-10-24")
        after = deepcopy(data["rows"])
        after[1].update(gross_accrued=base_amount, usc_base=base_amount, usc_accrued=usc)
        amounts = dict(details, action="amounts", document_number=3, rows=after,
                       declaration=dict(data["declaration"], filing_date="2026-10-25"),
                       parent_sha256=first["document_sha256"])

        async def render(change):
            return await compare_history(db, **scope, data=HistoryPreview(**_request(history, change)))

        for wrong in (dict(amounts, action="replace"), dict(amounts, report_type="new"),
                      dict(amounts, parent_sha256=original["document_sha256"]),
                      dict(amounts, rows=[after[0], dict(after[1], first_name="Підміна")]),
                      dict(amounts, rows=[after[0], dict(after[1], usc_accrued="2200.01")])):
            with pytest.raises(FormFieldError):
                await render(wrong)

        result = await render(amounts)
        assert result["official_generation"] == "BLOCKED" and not result["regulator_accepted"]
        assert result["original_positions"] == result["revised_positions"] == [2]
        assert result["signed_reconciliation"]["usc_accrued"] == sign + "22.00"
        assert result["physical_totals"]["R01G20"] == "22.00"
        assert "D1_CORRECTION_DELTA_SOURCE" in result["unresolved_dependencies"]
        body = ET.fromstring(b64decode(result["candidate_xml"]["content_base64"])).find("DECLARBODY")
        assert body.findtext("HZU") == "1"
        assert body.findtext("T1RXXXXG9") == direction
        for tag, value in (("16", "100.00"), ("17", "100.00"), ("20", "22.00")):
            assert body.findtext("T1RXXXXG" + tag) == body.findtext("R01G" + tag) == value
        assert body.find("T1RXXXXG25") is body.find("T1RXXXXG14") is None
        replay = HistoryReplay(**_request(history, amounts), trusted_result_sha256=result["result_sha256"],
                               candidate_xml=result["candidate_xml"])
        assert (await compare_history(db, **scope, data=replay))["matched"]
        # Same-day correction and reversal. The next valid parent alone must
        # not allow a byte-for-byte replay of the first corrected document.
        same_day = deepcopy(history)
        _append(same_day, amounts, result["candidate_xml"], company, "2026-10-25")
        reversal = dict(amounts, document_number=4, parent_sha256=result["document_sha256"], rows=data["rows"])
        reversed_day = await compare_history(db, **scope, data=HistoryPreview(**_request(same_day, reversal)))
        _append(same_day, reversal, reversed_day["candidate_xml"], company, "2026-10-25")
        duplicate = dict(amounts, parent_sha256=reversed_day["document_sha256"])
        with pytest.raises(FormFieldError, match="already present"):
            await compare_history(db, **scope, data=HistoryPreview(**_request(same_day, duplicate)))
        fresh = await compare_history(db, **scope, data=HistoryPreview(
            **_request(same_day, dict(duplicate, document_number=5))))
        assert fresh["document_sha256"] != result["document_sha256"]
        assert fresh["signed_reconciliation"] == result["signed_reconciliation"]
        _append(history, amounts, result["candidate_xml"], company, "2026-10-26")
        undo = dict(amounts, document_number=4, parent_sha256=result["document_sha256"], rows=data["rows"],
                    declaration=dict(data["declaration"], filing_date="2026-10-27"))
        restored = await render(undo)
        assert restored["history"][-1]["signed_reconciliation"]["usc_accrued"] == sign + "22.00"
        assert restored["signed_reconciliation"]["usc_accrued"] == ("-22.00" if not sign else "22.00")
        assert await count(db) == 0
        await still_draft(db, report)


async def test_person_transfer_is_not_a_detail_edit_even_when_totals_remain_identical(annex_engine):
    from app.services.payroll_annex_history import HistoryPreview, compare_history
    from app.services.payroll_regulatory_draft_archive import create_draft_archive
    from app.services.payroll_regulatory_form_fields import FormFieldError

    sessions = async_sessionmaker(annex_engine, expire_on_commit=False)
    async with sessions() as db:
        report, args = await draft_case(db, "d1", inputs("d1"))
        request = comparison("d1", "correction", args)
        before = request["original"]["rows"]
        before[1].update(gross_accrued="9900.00", usc_base="9900.00", usc_accrued="2178.00")
        original = build_original_form_preview("d1", **request["original"])
        request["receipt"]["document_sha256"] = original["document_sha256"]
        request["rows"] = [dict(old, first_name=other["first_name"], insured_identity=other["insured_identity"])
                           for old, other in zip(before, reversed(before), strict=True)]
        with pytest.raises(FormFieldError, match="between people"):
            await create_draft_archive(db, **request)
        data = wire(request)
        history = dict(kind="d1", original=data["original"], receipt=data["receipt"], deadline=data["deadline"],
                       original_xml=_file(original["xml"], "PRIVATE origin"), steps=[])
        change = dict(document_number=2, action="replace", parent_sha256=original["document_sha256"],
                      **{k: data[k] for k in ("report_type", "tax_office_code", "declaration", "rows")})
        with pytest.raises(FormFieldError, match="between people"):
            await compare_history(db, company_id=report.company_id, report_id=report.id,
                                  data=HistoryPreview(**_request(history, change)))
        request["rows"] = [before[0], dict(before[1], first_name="Тест")]
        assert (await create_draft_archive(db, **request)).archive_sha256
        assert await count(db) == 0
        await still_draft(db, report)

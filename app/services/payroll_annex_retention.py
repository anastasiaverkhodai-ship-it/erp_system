"""Immutable candidate archives for D1/D5/D6. Never an official filing.

A retry reuses stored bytes. Reconciliation is deliberately different: the
caller supplies a detached digest and inputs from an independent source and
the application renders a fresh document against the current draft.
"""
from asyncio import to_thread
from types import SimpleNamespace
from base64 import b64decode, b64encode
from datetime import date
from decimal import Decimal
from hashlib import sha256
from hmac import compare_digest
import json
import re
import xml.etree.ElementTree as ET

from sqlalchemy import select

from app.models.company import Company
from app.models.payroll_annex_archive import PayrollAnnexArchive as Archive
from app.models.payroll_regulatory_report import (
    PayrollRegulatoryReport as Report, PayrollRegulatoryReportRow as ReportRow,
)
from app.models.user import User
from app.services.payroll_regulatory_draft_archive import create_draft_archive, verify_draft_archive
from app.services.payroll_regulatory_form_fields import CONTRACT_SHA256, FormFieldError
from app.services.payroll_regulatory_xsd_contract import FORMS, HASHES, validate_electronic_structure


class ArchiveMissing(LookupError):
    """Do not reveal whether a report or archive exists in another company."""


def _check(condition):
    if not condition:
        raise FormFieldError("Invalid or conflicting internal annex archive")


def _positive(value):
    _check(type(value) is int and 0 < value <= 2147483647)


def _digest(value):
    _check(type(value) is str and re.fullmatch(r"[a-f0-9]{64}", value))
    return value


def _json(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True,
                      separators=(",", ":"), allow_nan=False).encode("utf-8")


def _fingerprint(value):
    """Type-tag values so a caller cannot substitute a string or JSON digest for bytes."""
    if type(value) is dict:
        _check(all(type(key) is str for key in value))
        return ["object", {k: _fingerprint(v) for k, v in value.items()}]
    if type(value) in (tuple, list):
        return ["array", [_fingerprint(v) for v in value]]
    if type(value) is bytes:
        return ["bytes", sha256(value).hexdigest()]
    if type(value) is date:
        return ["date", value.isoformat()]
    if type(value) is Decimal and value.is_finite():
        return ["decimal", str(value)]
    _check(value is None or type(value) in (int, str, bool))
    return value


def request_digest(sources):
    return sha256(_json(_fingerprint(sources))).hexdigest()


_MARKERS = {"original": ("1", "HZ"), "new": ("2", "HZN"), "correction": ("3", "HZU")}


def _validate_envelope(packet, xml, company_id, report_id):
    _check(set(packet) == {"schema", "document_type", "schema_sha256", "common_types_sha256",
                           "field_contract_sha256", "preview", "xml_base64"})
    p = packet["preview"]
    scope = p["draft_scope"]
    _check(set(scope) == {"company_id", "report_id", "revision", "period_id", "kind", "reporting_month"})
    for key in ("company_id", "report_id", "period_id", "revision"):
        _positive(scope[key])
    kind, mode = scope["kind"], packet["document_type"]
    _check(kind in ("d1", "d5", "d6") and mode in _MARKERS)
    _check(scope["company_id"] == company_id and scope["report_id"] == report_id)
    _check(packet["schema"] == "payroll-internal-draft-xml-v1"
           and packet["field_contract_sha256"] == CONTRACT_SHA256
           and packet["common_types_sha256"] == HASHES["common_types"]
           and packet["schema_sha256"] == HASHES[FORMS[kind]])
    _check(p["form_code"] == FORMS[kind] and p["official_generation"] == "BLOCKED"
           and p["structure_valid"] is True and p["regulator_accepted"] is False
           and p["statutory_mapping_approved"] is False
           and type(p["unresolved_dependencies"]) is list and p["unresolved_dependencies"]
           and all(type(item) is str and item for item in p["unresolved_dependencies"])
           and {"INDEPENDENT_DECLARATION_AND_ROW_SOURCE_REVIEW", "FORM_APPLICABILITY",
                "REPORT_HEADER_SOURCE_BINDING"} <= set(p["unresolved_dependencies"])
           and type(p["row_count"]) is int and 1 <= p["row_count"] <= 10000)
    _digest(p["input_sha256"])
    month = date.fromisoformat(scope["reporting_month"] + "-01")
    _check(month >= date(2026, 7, 1) and month.isoformat()[:7] == scope["reporting_month"])
    if mode == "original":
        _check(p["status"] == "INTERNAL_PREVIEW_NOT_FOR_FILING"
               and p["field_contract_sha256"] == CONTRACT_SHA256
               and not {"source_proof", "report_type", "original_positions"} & p.keys())
    else:
        _check(p["status"] == "INTERNAL_CANDIDATE_NOT_FOR_FILING" and p["report_type"] == mode)
        keys = {"original_sha256", "receipt_evidence_sha256", "deadline_evidence_sha256"}
        proof = p["source_proof"]
        _check(keys <= set(proof) <= keys | {"succession_evidence_sha256"})
        for value in proof.values():
            _digest(value)
        positions = p["original_positions"]
        _check(positions == sorted(set(positions)) and len(positions) * 2 == p["row_count"]
               and all(type(i) is int and 1 <= i <= 10000 for i in positions))

    # Validate against the same pinned schemas even on retrieval. A digest
    # authenticates bytes relative to its source, not a document's semantics.
    validation = validate_electronic_structure(kind, xml)
    _check(validation["document_sha256"] == p["document_sha256"])
    tree = ET.fromstring(xml)
    stan, marker = _MARKERS[mode]
    body = tree.find("DECLARBODY")
    expected = {"C_DOC": "J05", "C_DOC_SUB": FORMS[kind][3:6], "C_DOC_VER": "11",
                "C_DOC_STAN": stan, "PERIOD_TYPE": "1", "PERIOD_MONTH": str(month.month),
                "PERIOD_YEAR": str(month.year)}
    _check(all(tree.findtext("DECLARHEAD/" + k) == v for k, v in expected.items()))
    _check(body is not None and body.findtext(marker) == "1"
           and len([t for _, t in _MARKERS.values() if body.find(t) is not None]) == 1
           and body.findtext("HZY") == str(month.year) and body.findtext("HZM") == str(month.month)
           and body.findtext("HTIN") == tree.findtext("DECLARHEAD/TIN")
           and body.findtext("HFILL") == tree.findtext("DECLARHEAD/D_FILL"))
    _check({e.attrib["ROWNUM"] for e in body if "ROWNUM" in e.attrib} ==
           {str(i) for i in range(1, p["row_count"] + 1)})


def inspect_archive(row):
    """Verify a stored envelope without replacing historic facts with current ones."""
    try:
        content = bytes(row.content)
        _check(0 < len(content) <= 32 * 1024 * 1024)
        _check(compare_digest(sha256(content).hexdigest(), _digest(row.archive_sha256)))
        packet = json.loads(content)
        _check(_json(packet) == content)
        xml = b64decode(packet["xml_base64"], validate=True)
        _check(b64encode(xml).decode("ascii") == packet["xml_base64"])
        _check(compare_digest(sha256(xml).hexdigest(), _digest(row.xml_sha256)))
        _validate_envelope(packet, xml, row.company_id, row.report_id)
        return packet, xml
    except (ValueError, KeyError, TypeError, RecursionError, ET.ParseError, OverflowError):
        raise FormFieldError("Retained internal annex failed integrity checks") from None


async def _inspect_loaded(row):
    # Keep ORM objects and their session on the event loop. Parse and validate
    # a detached value in a worker; the schema validator uses a subprocess.
    payload = SimpleNamespace(company_id=row.company_id, report_id=row.report_id,
                              content=bytes(row.content), archive_sha256=row.archive_sha256,
                              xml_sha256=row.xml_sha256)
    return await to_thread(inspect_archive, payload)


async def load_verified(db, *, company_id, archive_id=None, report_id=None):
    _positive(company_id)
    _check((archive_id is None) != (report_id is None))
    ref = {"id": archive_id} if archive_id is not None else {"report_id": report_id}
    _positive(next(iter(ref.values())))
    with db.no_autoflush:
        row = await db.scalar(select(Archive).filter_by(company_id=company_id, **ref)
                              .execution_options(populate_existing=True))
    if row is None:
        raise ArchiveMissing()
    packet, xml = await _inspect_loaded(row)
    return row, packet, xml


async def load(db, *, company_id, archive_id=None, report_id=None):
    row, _, _ = await load_verified(db, company_id=company_id, archive_id=archive_id, report_id=report_id)
    return row


async def require_empty_draft(db, *, company_id, report_id):
    _check(not await db.scalar(select(ReportRow.id).filter_by(
        company_id=company_id, payroll_regulatory_report_id=report_id).limit(1)))


def _source_digest(sources, native_comparison_sha256):
    # Separate an ERP-derived request from a manual submission of identical
    # XML fields. The comparison covers the original snapshot and current facts.
    if native_comparison_sha256 is None:
        return request_digest(sources)
    return request_digest({"schema": "annex-native-request-v1", "sources": sources,
                           "comparison_sha256": _digest(native_comparison_sha256)})


async def retain(db, *, actor_id, request_key, expected_archive_sha256, company_id, report_id,
                 native_comparison_sha256=None, **sources):
    """Lock in payroll order, render from validated inputs and insert once. Caller commits."""
    for value in (company_id, report_id, actor_id):
        _positive(value)
    _digest(expected_archive_sha256)
    _check(type(request_key) is str and re.fullmatch(r"[A-Za-z0-9_.:-]{8,120}", request_key))
    _check(not (db.new or db.dirty or db.deleted))
    sources = dict(sources, company_id=company_id, report_id=report_id)
    fingerprint = _source_digest(sources, native_comparison_sha256)
    company = await db.scalar(select(Company.id).where(
        Company.id == company_id, Company.is_active.is_(True)).with_for_update())
    if not company:
        raise ArchiveMissing()
    _check(await db.scalar(select(User.id).where(User.id == actor_id, User.is_active.is_(True))))
    saved = await db.scalar(select(Archive).filter_by(company_id=company_id, request_key=request_key)
                            .execution_options(populate_existing=True))
    if saved is not None:
        _check(saved.report_id == report_id and saved.actor_id == actor_id
               and saved.request_sha256 == fingerprint and saved.archive_sha256 == expected_archive_sha256)
        await _inspect_loaded(saved)
        return saved
    report = await db.scalar(select(Report.id).filter_by(
        company_id=company_id, id=report_id, report_kind=sources.get("kind"), status="draft",
    ).with_for_update())
    if not report:
        raise ArchiveMissing()
    _check(not await db.scalar(select(Archive.id).filter_by(company_id=company_id, report_id=report_id)))
    await require_empty_draft(db, company_id=company_id, report_id=report_id)
    archive = await create_draft_archive(db, **sources)
    _check(compare_digest(expected_archive_sha256, archive.archive_sha256))
    row = Archive(company_id=company_id, report_id=report_id, actor_id=actor_id,
                  request_key=request_key, request_sha256=fingerprint,
                  content=archive.content, archive_sha256=archive.archive_sha256,
                  xml_sha256=json.loads(archive.content)["preview"]["document_sha256"])
    await _inspect_loaded(row)
    db.add(row)
    await db.flush()
    return row


async def _replay(db, row, company_id, trusted_sha256, sources, native_comparison_sha256=None):
    _check(row.archive_sha256 == _digest(trusted_sha256))
    current = dict(sources, company_id=company_id)
    _check(row.report_id == current.get("report_id")
           and row.request_sha256 == _source_digest(current, native_comparison_sha256))
    await require_empty_draft(db, company_id=company_id, report_id=row.report_id)
    return await verify_draft_archive(db, content=bytes(row.content), trusted_sha256=trusted_sha256,
                                      **current)


async def reconcile(db, *, company_id, archive_id, trusted_sha256, **sources):
    row = await load(db, company_id=company_id, archive_id=archive_id)
    return await _replay(db, row, company_id, trusted_sha256, sources)


async def reconcile_by_report(db, *, company_id, report_id, trusted_sha256,
                              native_comparison_sha256=None, **sources):
    row = await load(db, company_id=company_id, report_id=report_id)
    matched = await _replay(db, row, company_id, trusted_sha256, dict(sources, report_id=report_id),
                            native_comparison_sha256)
    return row, matched

"""Offline checks for a detached fingerprint and a fail-closed renderer."""
from contextlib import nullcontext
from datetime import date
from hashlib import sha256
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from app.services import payroll_regulatory_draft_archive as archive
from app.services.payroll_regulatory_form_fields import FormFieldError
from test_payroll_regulatory_form_fields import row


pytestmark = pytest.mark.asyncio


def example():
    source = SimpleNamespace(
        revision=1, id=6, status="finalized", start_date=date(2026, 10, 1),
        end_date=date(2026, 10, 31), year=2026, month=10,
        name="Synthetic Company", edrpou="98765432",
    )
    db = SimpleNamespace(no_autoflush=nullcontext(), execute=AsyncMock(
        return_value=SimpleNamespace(one_or_none=lambda: source)))
    args = dict(company_id=8, report_id=3, kind="d5", rows=[row("d5")], tax_office_code="2601",
                declaration=dict(filing_date="2026-11-03", director_identity="0012345678",
                                 director_name="Synthetic director"))
    return db, source, args


@pytest.mark.parametrize("digest", [None, "", "0" * 64, True, b"fingerprint", "я" * 64])
async def test_untrusted_or_missing_digest_rejected_before_render(digest):
    db, _, args = example()
    with pytest.raises(FormFieldError, match="external archive fingerprint"):
        await archive.verify_draft_archive(db, content=b"untrusted", trusted_sha256=digest, **args)
    db.execute.assert_not_awaited()


@pytest.mark.parametrize("override", [
    {"kind": "4df"}, {"report_type": "correction"}, {"report_type": "new"},
    {"report_type": "unknown"}, {"official_generation": "APPROVED"},
    {"xml": b"supplied"}, {"totals": {}}, {"receipt": {}},
])
async def test_exact_input_contract(override):
    db, _, args = example()
    with pytest.raises(FormFieldError):
        await archive.create_draft_archive(db, **dict(args, **override))
    db.execute.assert_not_awaited()


async def test_reloads_draft_and_detects_source_drift_without_mutation():
    db, source, args = example()
    saved = await archive.create_draft_archive(db, **args)
    assert saved.archive_sha256 == sha256(saved.content).hexdigest()
    assert "xml_base64" not in repr(saved) and "Synthetic" not in repr(saved)
    packet = json.loads(saved.content)
    assert packet["preview"]["draft_scope"]["revision"] == 1
    assert saved == await archive.create_draft_archive(db, report_type="original", **args)
    source.revision += 1
    with pytest.raises(FormFieldError, match="independently rendered"):
        await archive.verify_draft_archive(db, content=saved.content, trusted_sha256=saved.archive_sha256, **args)
    assert db.execute.await_count == 3
    assert saved.archive_sha256 == sha256(saved.content).hexdigest()


@pytest.mark.parametrize("override", [
    {"official_generation": "ALLOWED"}, {"statutory_mapping_approved": 0},
    {"regulator_accepted": True}, {"structure_valid": 1}, {"status": "GENERATED"},
    {"form_code": "J0510111"}, {"document_sha256": "0" * 64},
    {"draft_scope": {}}, {"report_type": "new"}, {"unresolved_dependencies": []},
])
async def test_renderer_cannot_elevate_status_or_substitute_form(monkeypatch, override):
    db, _, args = example()
    result = await archive.draft_preview(db, **args)
    monkeypatch.setattr(archive, "draft_preview", AsyncMock(return_value=dict(result, **override)))
    with pytest.raises(FormFieldError, match="internal draft controls"):
        await archive.create_draft_archive(db, **args)

"""Static checks only. No database or production imports."""
import csv
from io import StringIO
import json
from pathlib import Path

import pytest

from scripts import verify_phase13_review_bundle as review


ROOT = Path(__file__).resolve().parents[2]


def test_review_graph_is_reproducible_and_has_no_decisions():
    manifest = json.loads((ROOT / review.TARGET / "review_manifest.json").read_bytes())
    assert review.verify(ROOT) == review.digest((ROOT / review.TARGET / "review_manifest.json").read_bytes())
    assert manifest["approval_count"] == 0 and manifest["official_generation"] == "BLOCKED"
    assert manifest["r12h"] == "OPEN" and manifest["pending_independent_review"] == 205
    assert manifest["historical_rule_exceptions"] == {review.D6_SEASON: review.D6_NOTE}
    for name, count in (("field_review.csv", 205), ("evidence_receipt.csv", 7)):
        content = (ROOT / review.TARGET / name).read_bytes()
        assert review.digest(content) == manifest["unsigned_templates_sha256"][name]
        rows = list(csv.DictReader(StringIO(content.decode("utf-8-sig"))))
        assert len(rows) == count
        assert not any(row["decision"] or row["reviewer_ref"] or row["signed_decision_sha256"] for row in rows)
        if count == 205:
            assert [r["review_id"] for r in rows if r["r12h"] == "DIRECT"] == ["4df:rows:T1RXXXXG03"]
            assert [r["review_id"] for r in rows if r["baseline_rule_superseded_by"]] == [review.D6_SEASON]
            assert all(row["current_code_locators"] for row in rows)
        else:
            assert tuple(row["id"] for row in rows) == review.ROLES


@pytest.mark.parametrize("target,expected", [
    ("field", "Unexpected independent decision"),
    ("owner", "signed record"),
    ("overlay", "Overlay points"),
    ("tampered_document", "Document hash mismatch"),
    ("correction_url", "Invalid provision"),
    ("symbol", "Missing or ambiguous source symbol"),
])
def test_mixed_versions_and_simulated_review_claims_cannot_rebuild(monkeypatch, target, expected):
    original = review.Sources.json

    def mutate(self, rel):
        data = original(self, rel)
        if rel == review.CANDIDATES + "field_candidates.json":
            row = data["fields"][0]
            if target == "field":
                row["approved_mapping"] = True
            if target == "tampered_document":
                row["physical_contract"]["official_labelled_pdf"]["sha256"] = "0" * 64
            if target == "correction_url":
                row["correction"]["anchors"][0]["url"] = "https://example.invalid"
            if target == "symbol":
                row["erp_binding"]["existing_projection"][0]["symbol"] = "removed_definition"
        if rel == review.LEGAL + "r12h_evidence_register.json" and target == "owner":
            data["items"][0]["approval"] = True
        if rel == review.NATIVE and target == "overlay":
            data["baseline_sha256"] = "0" * 64
        return data

    monkeypatch.setattr(review.Sources, "json", mutate)
    with pytest.raises(ValueError, match=expected):
        review.compile_bundle(ROOT)


def test_path_escape_and_spreadsheet_formulas_are_rejected():
    with pytest.raises(ValueError, match="Non-project"):
        review.Sources(ROOT).read("../external")
    with pytest.raises(ValueError, match="Unsafe spreadsheet"):
        review.csv_bytes([{"review_id": "=1+1"}])

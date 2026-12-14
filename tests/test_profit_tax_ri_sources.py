"""Offline cross-checks for the RI/AM review notes. No database or HTTP client."""
import json
import re
from hashlib import sha256
from pathlib import Path
from urllib.parse import urlsplit


ROOT = Path(__file__).resolve().parents[1]
DOCS = ROOT / "docs"
SOURCES = DOCS / "phase14_sources"
EVIDENCE = json.loads((SOURCES / "ri_am.json").read_text(encoding="utf-8"))
BASE = json.loads((SOURCES / "manifest.json").read_text(encoding="utf-8"))


def local_file(path):
    resolved = path.resolve(strict=True)
    assert resolved.is_relative_to(ROOT) and resolved.is_file(), path
    return resolved


def test_ri_am_and_declaration_match_retained_official_pdfs():
    assert EVIDENCE["as_of"] == BASE["as_of"] == "2026-12-14"
    assert ROOT / EVIDENCE["parent_manifest"] == SOURCES / "manifest.json"
    assert set(EVIDENCE["forms"]) == {"J0100130", "J0111830", "J0110630"}
    forms = {f["id"]: f for f in BASE["declaration"]["forms"]}
    fingerprint = sha256()
    for code, form in sorted(EVIDENCE["forms"].items()):
        assert form == {key: forms[code][key] for key in ("url", "path", "pages", "sha256")}
        assert form["url"] == f"https://cabinet.tax.gov.ua/ws/api/public/forms/pdf/{code}"
        pdf = local_file(ROOT / form["path"]).read_bytes()
        assert pdf.startswith(b"%PDF-") and pdf.rstrip().endswith(b"%%EOF")
        assert sha256(pdf).hexdigest() == form["sha256"]
        fingerprint.update(f"{code} {form['sha256']}\n".encode("ascii"))
    assert fingerprint.hexdigest() == "ce146d109cb7360800413805b7c321f3707adf5db2223c7b6027c5c920820842"


def test_ri_references_point_inside_verified_tax_code_fragments():
    source = EVIDENCE["tax_code"]
    assert source["path"] == BASE["tax_code"]["path"]
    raw = local_file(ROOT / source["path"]).read_bytes()
    assert sha256(raw).hexdigest() == source["sha256"] == BASE["tax_code"]["sha256"]
    assert source["edition"] == next(a["edition"] for a in BASE["acts"] if a["nreg"] == "2755-17")
    spans = BASE["tax_code"]["selected_fragments"] | source["additional_fragments"]
    assert {"14.1.11", "14.1.277-1", "140.6.2", "XX.4.43", "XX.4.43-1", "XX.4.52"} <= spans.keys()
    for label, item in spans.items():
        start, end = item["start"], item["end_exclusive"]
        assert 0 <= start < end <= len(raw), label
        fragment = raw[start:end]
        assert fragment.startswith(f'<a name="{item["anchor"]}"></a>'.encode("ascii")), label
        assert sha256(fragment).hexdigest() == item["sha256"], label
    for code, row in EVIDENCE["ri"]["rows"].items():
        span = spans[row["rule"]]
        fragment = raw[span["start"]:span["end_exclusive"]]
        assert f'<a name="{row["anchor"]}"></a>'.encode("ascii") in fragment, code
        assert 1 <= row["page"] <= EVIDENCE["forms"]["J0111830"]["pages"]


def test_ri_directions_election_exceptions_and_transfer():
    ri = EVIDENCE["ri"]
    assert ri["id"] == "J0111830"
    rows = ri["rows"]
    plus = "1.1.1 1.1.1.1 1.1.2 1.1.3 1.1.4 2.1.1 2.1.2 2.1.3 3.1.14 3.1.16 3.1.17"
    minus = "1.2.1 1.2.1.1 1.2.1.2 1.2.2 1.2.3 2.2.1 2.2.1.1 2.2.2 2.2.3 3.2.4 3.2.6"
    assert {k: v["side"] for k, v in rows.items()} == {
        **dict.fromkeys(plus.split(), "increase"), **dict.fromkeys(minus.split(), "decrease")
    }
    assert {k: v["rule"] for k, v in rows.items() if v["retained_under_134_1_1_election"]} == {
        "3.2.4": "140.4.4", "3.1.14": "140.5.16", "3.2.6": "140.4.8",
        "3.1.16": "140.6.1", "3.1.17": "140.6.3",
    }
    assert "140.6.2" in ri["authority_only"]
    assert not {r["rule"] for r in rows.values()} & ri["authority_only"].keys()
    assert ri["provision_exclusions"]["rows"] == ["2.1.1", "2.2.1", "2.2.1.1"]
    assert len(ri["provision_exclusions"]["excluded"]) == 3
    assert ri["grants"]["definition"] == "14.1.277-1"
    assert EVIDENCE["references"][ri["grants"]["provider_list"]].endswith("867-2021-%D0%BF")
    assert ri["totals"] == {
        "page": 14, "01": "increase", "02": "decrease", "03": "01 - 02", "target": "J0100130:03",
    }


def test_am_rows_exclusions_and_transfer_to_ri():
    am = EVIDENCE["am"]
    assert am["id"] == "J0110630" and am["page"] == 1
    assert set(am["columns"]) == {"1", "2", "3", "4", "5"}
    assert am["fixed_assets"] == [f"А{n}" for n in range(1, 17)]
    assert am["intangibles"] == [f"Н{n}" for n in range(1, 7)]
    assert set(am["crossed_out_3_to_5"]) == {"А1", "А10", "А11", "А13"}
    assert set(am["accelerated_only"]) == {"А3.1", "А4.1", "А5.1", "А9.1"}
    assert am["totals"] == {
        "А17": "А1–А16", "Н7": "Н1–Н6", "1.2.1": "А17 + Н7",
        "transfer_column": 5, "target": "J0111830:1.2.1",
    }
    assert am["capitalized_interest"]["direct_addition_to_1_2_1"] is False
    assert am["inventory_table_decision_year"] == 2020


def test_ri_am_and_version_references_resolve_offline():
    for url in EVIDENCE["references"].values():
        parts = urlsplit(url)
        assert parts.scheme == "https" and parts.hostname.endswith(".gov.ua")
    for filename in ("phase14_ri_am_sources.md", "phase14_2026_versions.md"):
        contents = (DOCS / filename).read_text(encoding="utf-8")
        for href in re.findall(r"\]\(([^)]+)\)", contents):
            parts = urlsplit(href)
            if parts.scheme:
                assert parts.scheme == "https" and parts.hostname
            else:
                target = local_file(DOCS / parts.path)
                if parts.fragment:
                    assert f'name="{parts.fragment}"'.encode() in target.read_bytes()

"""Offline provenance and applicability checks for the Ukrainian treasury guidance."""
from datetime import date, datetime
from hashlib import sha256
import json
from pathlib import Path
import re
from urllib.parse import urlsplit

import pytest


DOCS = Path(__file__).resolve().parents[1] / "docs"
RULES = (DOCS / "phase17_rules.md").read_text(encoding="utf-8")
BASE = DOCS / "phase15_sources"
EVIDENCE = DOCS / "phase17_sources/evidence.json"
RECORD = json.loads(EVIDENCE.read_bytes())
JUSTICE = json.loads((BASE / "justice.json").read_bytes())
ENTRIES = {row["number"]: row for row in RECORD["entries"]}
CARDS, EDITIONS = RECORD["catalogs"]
ACTS = {line.split("\t")[1]: line.split("\t") for line in CARDS["rows"]}
AS_OF = date(2026, 12, 14)
DATES = {
    "148": "2018-01-05", "100": "2024-08-29", "75": "2018-07-07", "209": "2022-09-28",
    "41": "2023-04-01", "99": "2025-11-01", "163": "2022-08-01", "179": "2023-12-28",
    "14": "2025-02-11", "30": "2025-03-15", "20": "2026-03-03", "83": "2026-08-01",
    "122": "2026-10-23",
}


def check_source(doc, host):
    parsed = urlsplit(doc["url"])
    assert parsed.scheme == "https" and parsed.netloc == host
    assert re.fullmatch("[0-9a-f]{64}", doc["source_sha256"])
    assert doc["source_bytes"] > 0


def test_retained_sources_and_rights():
    assert sha256(EVIDENCE.read_bytes()).hexdigest() == "ed5fa529d98bee8ce49d5640befce8fd2c79a0e17e1ec4647cf6b4eec9fa3b89"
    assert sha256((BASE / "justice.json").read_bytes()).hexdigest() == (
        "bc82ae290ca5adb8e72597844d7d94ea8f1d132549f0a080ee2f6d8966062a09")
    assert date.fromisoformat(RECORD["as_of"]) == AS_OF
    info = RECORD["registry"]
    assert info["snapshot"] == JUSTICE["snapshot"] == "2026-12-06"
    assert info["url"] == JUSTICE["resource"] and info["url"] in RULES
    assert info["version"] == JUSTICE["version"] == 342
    assert info["archive_sha256"] == JUSTICE["archive"]["sha256"]
    assert info["license"] == JUSTICE["license"] and info["license"] in RULES
    assert len(ENTRIES) == len(RECORD["entries"]) == len(DATES) == 13
    assert len(ACTS) == len(CARDS["rows"]) == 14
    assert len(set(EDITIONS["rows"])) == len(EDITIONS["rows"]) == 51
    assert sum(len(row["excerpts"]) for row in ENTRIES.values()) == 32


def test_pinned_vru_catalogs_and_current_accounting_law():
    manifest = json.loads((BASE / "manifest.json").read_bytes())
    for source, key in zip(RECORD["catalogs"], ["acts.tsv", "editions.tsv"], strict=True):
        check_source(source, "data.rada.gov.ua")
        assert datetime.fromisoformat(source["retrieved_utc"]).date() == AS_OF
        assert {line.split("\t")[1] for line in source["rows"]} == set(ACTS)
        for field in ("member", "url", "source_bytes", "source_sha256"):
            assert source[field] == manifest["retained"][key][field]
    assert "5\tЧинний" in (BASE / "states.tsv").read_text()
    assert all(row[3] == "5" for row in ACTS.values())
    [accounting] = [row for row in (BASE / "acts.tsv").read_text().splitlines() if "\t996-14\t" in row]
    assert accounting.endswith("\t20260401")
    html = (BASE / "d39062.htm").read_bytes()
    assert sha256(html).hexdigest() == manifest["retained"]["d39062.htm"]["sha256"]
    for anchor in ("n134", "n157", "n174", "n179"):
        assert f'name="{anchor}"'.encode() in html and f"d39062.htm#{anchor}" in RULES


@pytest.mark.parametrize("nreg,edition", [
    ("1591-20", "20260626"), ("v0148500-17", "20240829"),
    ("v0075500-18", "20251101"), ("v0163500-22", "20261023"),
])
def test_applicable_editions(nreg, edition):
    versions = [line.split("\t")[2] for line in EDITIONS["rows"] if line.split("\t")[1] == nreg]
    assert max(day for day in versions if day <= AS_OF.strftime("%Y%m%d")) == ACTS[nreg][8] == edition
    assert f"/laws/show/{nreg}/ed{edition}#Text" in RULES
    if nreg == "1591-20":
        assert "30000101" in versions and edition != max(versions)


def test_instruction_and_consent_are_separate_from_internal_review():
    law = RECORD["law"]
    check_source(law, "data.rada.gov.ua")
    assert law["url"].endswith("d" + ACTS["1591-20"][0] + ".htm")
    check_source(law["as_confirmed_by"], "bank.gov.ua")
    assert law["as_confirmed_by"]["url"] in RULES
    assert law["applies_from"] == DATES["163"]
    for ref, anchor, term in zip(law["excerpts"], ["n658", "n682", "n684"],
                                 ["інструкції", "згоду", "договором"], strict=True):
        assert ref["anchor"] == anchor and term in ref["text"]
        assert law["url"] + "#" + anchor in RULES
        assert ref["line"] > 0 and re.fullmatch("[0-9a-f]{64}", ref["raw_line_sha256"])
    assert "07.08.2025" in ENTRIES["14"]["timing"]
    assert "01.01.2024" in ENTRIES["179"]["timing"]
    assert "п. 4" in ENTRIES["163"]["timing"]


@pytest.mark.parametrize("number", DATES)
def test_nbu_cross_check_with_ministry_register(number):
    row = ENTRIES[number]
    adopted = datetime.strptime(row["adopted"], "%d.%m.%Y").date()
    effective = date.fromisoformat(row["effective"])
    published = date.fromisoformat(row["published"])
    assert adopted <= published <= effective <= AS_OF
    assert effective.isoformat() == DATES[number]
    assert effective.strftime("%d.%m.%Y") in RULES
    assert ACTS[row["nreg"]][5] == f"70:{adopted:%Y%m%d}:{number}"
    assert row["status"] == "Чинний"
    nbu = row["nbu"]
    for source in (nbu, nbu["pdf"]):
        check_source(source, "bank.gov.ua")
    key = f"{adopted:%d%m%Y}_{number}"
    assert nbu["url"].endswith("Resolution_" + key) and nbu["url"] in RULES
    assert urlsplit(nbu["pdf"]["url"]).path == f"/admin_uploads/law/{key}.pdf"
    assert datetime.fromisoformat(nbu["retrieved_utc"]).date() == AS_OF
    for part, archive in (("card", "cards"), ("document", "texts")):
        ref = row[part]
        assert 0 <= ref["start"] < ref["end_exclusive"] <= JUSTICE[archive]["xml"]["bytes"]
        assert re.fullmatch("[0-9a-f]{64}", ref["sha256"])
    assert row["excerpts"]
    for piece in row["excerpts"]:
        text = piece["text"].encode("utf-8")
        assert row["document"]["start"] <= piece["start"] < piece["end_exclusive"] <= row["document"]["end_exclusive"]
        assert len(text) == piece["end_exclusive"] - piece["start"]
        assert sha256(text).hexdigest() == piece["sha256"]


def test_statement_rules_reference_the_changed_text():
    statement = " ".join(x["text"] for x in ENTRIES["209"]["excerpts"])
    assert "вхідного залишку" in statement and "вихідного залишку" in statement
    assert "за операційний день" in statement and "первинним документом" in statement
    assert "самостійно встановлений ними ліміт каси" in ENTRIES["100"]["excerpts"][0]["text"]
    assert "після прийняття до виконання" in ENTRIES["30"]["excerpts"][0]["text"]
    assert "фактичного отримувача" in ENTRIES["20"]["excerpts"][1]["text"]

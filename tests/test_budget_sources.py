"""Verify the frozen budgeting sources without network requests or a live database."""
from datetime import datetime
from hashlib import sha256
import json
from pathlib import Path
import re

import pytest


DOCS = Path(__file__).resolve().parents[1] / "docs"
BASE = DOCS / "phase15_sources"
EVIDENCE = DOCS / "phase16_sources/evidence.json"
RECORD = json.loads(EVIDENCE.read_bytes())
MANIFEST = json.loads((BASE / "manifest.json").read_bytes())
JUSTICE = json.loads((BASE / "justice.json").read_bytes())
ENTRIES = {row["nreg"]: row for row in RECORD["entries"]}
REFERENCES = {row["nreg"]: row for row in JUSTICE["entries"]}
RULES = (DOCS / "phase16_rules.md").read_text(encoding="utf-8")
EDITIONS = {"z0288-00": "20220729", "z0750-99": "20230217",
            "z0751-99": "20230101", "z1025-03": "20260101"}


def test_budget_uses_pinned_sources():
    assert sha256(EVIDENCE.read_bytes()).hexdigest() == "59f5d3b7b4f5bad3754022fe775d326675353a80aad338c8fb454b3fd01b5926"
    assert sha256((BASE / "manifest.json").read_bytes()).hexdigest() == (
        "4a5402864195e484900b3bfb3aa85d0ce81465a165e17be88c296c7ac3ddb99a"
    )
    assert sha256((BASE / "justice.json").read_bytes()).hexdigest() == MANIFEST["justice_extract"]["sha256"]
    assert RECORD["as_of"] == MANIFEST["as_of"] == "2026-12-14"
    assert RECORD["registry"]["archive_sha256"] == JUSTICE["archive"]["sha256"]
    assert RECORD["registry"]["snapshot"] == JUSTICE["snapshot"] == "2026-12-06"
    assert RECORD["registry"]["version"] == JUSTICE["version"] == 342
    assert RECORD["registry"]["resource"] in RULES
    assert len(ENTRIES) == len(RECORD["entries"]) == 11
    assert sum(len(row["excerpts"]) for row in ENTRIES.values()) == 26


def test_catalogs_use_same_authoritative_archives_as_ledger():
    for item, name in zip(RECORD["catalogs"], ("acts.tsv", "editions.tsv"), strict=True):
        prior = MANIFEST["retained"][name]
        for field in ("member", "url", "source_bytes", "source_sha256"):
            assert item[field] == prior[field]
        assert item["url"].startswith("https://data.rada.gov.ua/ogd/zak/laws/data/csv/")
        assert item["retrieved_utc"][:10] == RECORD["as_of"]
        assert {line.split("\t")[1] for line in item["rows"]} == EDITIONS.keys()
    cards, editions = RECORD["catalogs"]
    assert len(cards["rows"]) == 4
    assert len(editions["rows"]) == len(set(editions["rows"])) == 65


@pytest.mark.parametrize("nreg,ed", EDITIONS.items())
def test_edition_date_and_registration(nreg, ed):
    card, updates = RECORD["catalogs"]
    [row] = [s.split("\t") for s in card["rows"] if s.split("\t")[1] == nreg]
    dates = [s.split("\t")[2] for s in updates["rows"] if s.split("\t")[1] == nreg]
    doc = ENTRIES[nreg]
    assert len(dates) == len(set(dates))
    assert max(x for x in dates if x <= "20261214") == row[-1] == doc["ed"] == ed
    assert row[6].split(":")[-1] == doc["registration"]
    assert row[5].split(":")[-1] == doc["order"]
    assert datetime.strptime(row[5].split(":")[1], "%Y%m%d").strftime("%d.%m.%Y") == doc["adopted"]
    assert doc["url"] == f"https://zakon.rada.gov.ua/laws/show/{nreg}/ed{ed}#Text"
    assert doc["url"] in RULES


def test_amending_orders_and_dates():
    for ids, publication, effective, base in (
        (("z1315-22", "z1357-22"), "18.11.2022", "20230101", "z0751-99"),
        (("z1744-25", "z1809-25"), "23.12.2025", "20260101", "z1025-03"),
    ):
        for key in ids:
            order = ENTRIES[key]
            assert order["publication"].split("#")[1] == publication
            assert order["url"] in RULES
        assert datetime.strptime(publication, "%d.%m.%Y") < datetime.strptime(effective, "%Y%m%d")
        assert ENTRIES[base]["ed"] == effective
        assert effective[:4] in ENTRIES[ids[0]]["excerpts"][0]["text"]
    assert "єдиним внеском" in ENTRIES["z1744-25"]["excerpts"][1]["text"]
    assert "заробітну плату" in ENTRIES["z1809-25"]["excerpts"][1]["text"]


def test_document_and_excerpt_byte_ranges():
    for key, row in ENTRIES.items():
        doc = REFERENCES[key] if "record_link" in row else row
        assert doc["status"] == "Чинний"
        assert doc["issuer"] == "Міністерство фінансів України"
        for name, archive in (("card", "cards"), ("document", "texts")):
            block = doc[name]
            assert 0 <= block["start"] < block["end_exclusive"] <= JUSTICE[archive]["xml"]["bytes"]
            assert re.fullmatch("[0-9a-f]{64}", block["sha256"])
        prev = doc["document"]["start"]
        assert row["excerpts"]
        for item in row["excerpts"]:
            content = item["text"].encode("utf-8")
            assert prev <= item["start"] < item["end_exclusive"] <= doc["document"]["end_exclusive"]
            assert len(content) == item["end_exclusive"] - item["start"]
            assert sha256(content).hexdigest() == item["sha256"]
            prev = item["end_exclusive"]


def test_law_anchors_and_time_boundaries():
    law = (BASE / "d39062.htm").read_bytes()
    assert sha256(law).hexdigest() == MANIFEST["retained"]["d39062.htm"]["sha256"]
    for anchor in (13, 47, 89, 134, 157, 179):
        assert f'd39062.htm#n{anchor})' in RULES
        assert f'name="n{anchor}"'.encode() in law
    [standard] = [x for x in MANIFEST["acts"] if x["nreg"] == "z0336-13"]
    assert standard["edition_url"] in RULES
    assert standard["ed"] == "20251223" and "20270101" in standard["future"]
    assert "/ed20270101" not in RULES
    for target in re.findall(r"\]\(([^)#]+)", RULES):
        if not target.startswith("https://"):
            assert (DOCS / target).is_file()

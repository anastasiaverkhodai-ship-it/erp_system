"""Offline cross-checks for the dated legal references, not a normative approval."""
from datetime import date
from hashlib import sha256
import json
from pathlib import Path

import pytest


DOCS = Path(__file__).resolve().parents[1] / "docs"
ROOT = DOCS / "phase19_sources"
DATA = json.loads((ROOT / "evidence.json").read_bytes())
ACTS, EDITIONS = DATA["catalogs"]
CARDS = {s.split("\t")[1]: s.split("\t") for s in ACTS["rows"]}
ENTRIES = {entry["nreg"]: entry for entry in DATA["entries"]}
REGISTRY = json.loads((ROOT / DATA["register"]["metadata"]).read_bytes())
CUTOFF = date(2026, 12, 14)


def digest(content):
    return sha256(content).hexdigest()


def check_excerpt(clip, lower, upper):
    fragment = clip["text"].encode("utf-8")
    assert lower <= clip["start"] < clip["end_exclusive"] <= upper
    assert len(fragment) == clip["end_exclusive"] - clip["start"]
    assert clip["point"] and clip["sha256"] == digest(fragment)


def test_current_and_future_catalog_editions_are_distinct():
    assert date.fromisoformat(DATA["as_of"]) == CUTOFF
    shared = json.loads((DOCS / "phase15_sources/manifest.json").read_bytes())["retained"]
    assert len(CARDS) == len(ACTS["rows"]) == 6
    assert len(EDITIONS["rows"]) == len(set(EDITIONS["rows"])) == 295
    for cat, base, expected in (
        (ACTS, "acts.tsv", "1a83e4dedbf77bbe76a28d1677aa28e331f0ec0941ca636fc018471441796e00"),
        (EDITIONS, "editions.tsv", "d26fc8b780d2ae938a5f10ddab628bab7f70cc6ffa58021564dcb36e62203b3b"),
    ):
        assert cat["sha256"] == shared[base]["source_sha256"]
        assert cat["url"] == shared[base]["url"]
        assert cat["member"] == shared[base]["member"]
        assert cat["bytes"] == shared[base]["source_bytes"]
        assert digest("\n".join(cat["rows"]).encode()) == expected
    for item in [*DATA["entries"], DATA["tax"]]:
        key = item["nreg"]
        assert item["url"] == f"https://zakon.rada.gov.ua/laws/show/{key}#Text"
        editions = [date.fromisoformat(v) for _, k, v in (s.split("\t") for s in EDITIONS["rows"]) if key == k]
        assert max(d for d in editions if d <= CUTOFF) == date.fromisoformat(item["catalog_edition"])
        assert date.fromisoformat(CARDS[key][-1]) == date.fromisoformat(item["catalog_edition"])
        assert CARDS[key][5].split(":")[1:] == [item["issued"].replace("-", ""), item["number"]]
    assert set(CARDS) == set(ENTRIES) | {"2755-17"}
    assert "20270101" in [s.split("\t")[2] for s in EDITIONS["rows"] if s.split("\t")[1] == "2755-17"]


def test_ministry_register_provenance_and_amendment():
    source = DATA["register"]
    assert source["archive_sha256"] == REGISTRY["archive"]["sha256"]
    assert source["snapshot"] == REGISTRY["snapshot"] == "2026-12-06"
    assert source["version"] == REGISTRY["version"] == 342
    assert source["resource"] == REGISTRY["resource"] and source["license"] == REGISTRY["license"]
    assert REGISTRY["historical_texts_not_consolidated"]
    assert digest(json.dumps(DATA["entries"], sort_keys=True).encode()) == (
        "08f88afc2ae6624f353d031b85ef9fce5309fc1eed533bb5beee6f20d7e2a998")
    assert ENTRIES["z1386-26"]["number"] == "514"
    assert ENTRIES["z1386-26"]["registered"] == "2026-10-15"
    assert ENTRIES["z0168-95"]["catalog_edition"] == "2026-10-30"
    assert ENTRIES["z0751-99"]["catalog_edition"] == "2023-01-01"
    assert ENTRIES["z0725-99"]["catalog_edition"] == ENTRIES["z0085-00"]["catalog_edition"] == "2020-11-03"


@pytest.mark.parametrize("key", sorted(ENTRIES))
def test_registered_original_and_utf8_excerpt_ranges(key):
    item = ENTRIES[key]
    assert item["recorded_status"] == "Чинний"
    assert CARDS[key][6].split(":")[1:] == [item["registered"].replace("-", ""), item["register_number"]]
    for part, member in (("card", "cards"), ("original", "texts")):
        record = item[part]
        assert 0 <= record["start"] < record["end_exclusive"] <= REGISTRY[member]["xml"]["bytes"]
        assert len(bytes.fromhex(record["sha256"])) == 32
    assert item["excerpts"]
    for clip in item["excerpts"]:
        check_excerpt(clip, item["original"]["start"], item["original"]["end_exclusive"])


def test_tax_portal_paragraph_digests_are_separate_from_catalog_edition():
    tax = DATA["tax"]
    assert tax["catalog_edition"] == "2026-12-13"
    assert tax["page"] == "https://www.tax.gov.ua/nk/rozdil-v--podatok-na-dodanu-vartist/"
    assert digest(json.dumps(tax, sort_keys=True).encode()) == (
        "f1d641621a21c5a2fd5525856724c96aff0d95107ab98a7000c2be09032d846c")
    assert [r["point"] for r in tax["excerpts"]] == ["192.1", "198.6", "201.10"]
    for clip in tax["excerpts"]:
        check_excerpt(clip, 0, clip["paragraph_bytes"])
        assert len(bytes.fromhex(clip["paragraph_sha256"])) == 32
        assert clip["sha256"] != clip["paragraph_sha256"]

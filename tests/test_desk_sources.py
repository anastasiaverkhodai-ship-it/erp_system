"""Offline provenance and applicability checks for the Ukrainian workplace guide."""
from datetime import date, datetime
from hashlib import sha256
import json
from pathlib import Path
import re
from urllib.parse import quote, urlparse

import pytest


DOCS = Path(__file__).resolve().parents[1] / "docs"
RULES = (DOCS / "phase22_rules.md").read_text(encoding="utf-8")
REGISTER = json.loads((DOCS / "phase22_sources/evidence.json").read_bytes())
ACTS = {item["nreg"]: item for item in REGISTER["acts"]}
SOURCES = {item["id"]: item for item in REGISTER["documents"]}
CUTOFF = date(2026, 12, 14)
VERSIONS = {
    "2704-19": "2026-10-13", "2297-17": "2025-06-14", "875-12": "2026-01-10",
    "1315-18": "2025-08-28", "757-2023-п": "2024-02-08", "119-2024-п": "2025-12-05",
}


def fingerprint(key):
    return sha256(json.dumps(REGISTER[key], sort_keys=True, separators=(",", ":")).encode()).hexdigest()


@pytest.mark.parametrize("number", sorted(VERSIONS))
def test_edition_in_effect_for_private_workplace(number):
    act = ACTS[number]
    card = act["card"].split("\t")
    assert card[1] == number and card[3] == "5"
    rows = [line.split("\t") for line in act["history"]]
    assert all(row[1] == number for row in rows)
    # Only the third column is the edition date. Ignore future entries.
    dates = [datetime.strptime(row[2], "%Y%m%d").date() for row in rows]
    active = max(day for day in dates if day <= CUTOFF)
    assert active.isoformat() == act["edition"] == VERSIONS[number]
    assert active.strftime("%Y%m%d") == card[8]
    assert act["url"] == f"https://zakon.rada.gov.ua/laws/show/{quote(number)}/ed{card[8]}#Text"
    assert act["url"] in RULES and active.strftime("%d.%m.%Y") in RULES
    if number in {"875-12", "119-2024-п"}:
        assert date(2027, 1, 1) in dates


def test_source_integrity_and_cross_block_consistency():
    assert REGISTER["as_of"] == CUTOFF.isoformat()
    assert len(REGISTER["acts"]) == len(VERSIONS) and set(ACTS) == set(VERSIONS)
    assert {area for act in ACTS.values() for area in act["scope"]} == {f"22.{i}" for i in range(1, 8)}
    assert len(REGISTER["documents"]) == 8 and set(SOURCES) == set(ACTS) | {"119-2024-п-list", "WCAG22"}
    assert fingerprint("acts") == "32affaea63070eb00f897c7fd8d399af4d7ec0d98b89ee04a5e8e0ecc628c14a"
    assert fingerprint("documents") == "590db13b806ed73ba052432131f51705732255b63fc7ccf58f5f20fc2ddf5b35"
    previous = json.loads((DOCS / "phase21_sources/evidence.json").read_bytes())
    for now, then in zip(REGISTER["catalogs"], previous["catalogs"], strict=True):
        assert all(now[k] == then[k] for k in ("url", "sha256", "bytes", "member"))
    privacy = next(item for item in previous["documents"] if item["id"] == "2297-17")
    assert SOURCES["2297-17"]["sha256"] == privacy["sha256"]
    for item in REGISTER["documents"]:
        assert datetime.fromisoformat(item["retrieved_utc"]).date() == CUTOFF
        assert item["bytes"] > 0 and re.fullmatch(r"[a-f0-9]{64}", item["sha256"])
        assert urlparse(item["url"]).hostname in {"data.rada.gov.ua", "www.kmu.gov.ua", "www.w3.org"}
        for mark in item.get("anchors", []):
            assert 0 <= mark["offset"] <= item["bytes"] - len(mark["marker"].encode())


def test_amendment_link_and_wcag_checklist():
    appendix = SOURCES["119-2024-п-list"]["url"]
    assert SOURCES["119-2024-п"]["anchors"][1]["marker"] == appendix.split("/")[-1]
    assert appendix + "#page=37" in RULES and "п. 14 переліку" in RULES
    assert {a["point"] for a in SOURCES["757-2023-п"]["anchors"]} == {"3", "4"}
    wcag = SOURCES["WCAG22"]
    assert wcag["url"] in RULES and len(wcag["anchors"]) == 14
    checklist = RULES.split("## Орієнтири для приймання інтерфейсу")[1]
    for mark in wcag["anchors"]:
        assert re.search(r"(?<![\d.])" + re.escape(mark["point"]) + r"(?![\d.])", checklist)
    links = {a["url"] for a in [*ACTS.values(), *SOURCES.values()]}
    for link in re.findall(r"\]\(([^)]+)\)", RULES):
        assert link.removesuffix("#page=37") in links or link == "phase22_sources/evidence.json"

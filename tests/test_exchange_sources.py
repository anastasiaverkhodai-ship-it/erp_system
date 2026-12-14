"""Versioned primary sources for Phase 21. Offline, independent of production configuration."""
from datetime import date, datetime
from hashlib import sha256
import json
from pathlib import Path
import re
from urllib.parse import urlparse

import pytest


DOCS = Path(__file__).resolve().parents[1] / "docs"
RULES = (DOCS / "phase21_rules.md").read_text(encoding="utf-8")
REGISTER = json.loads((DOCS / "phase21_sources/evidence.json").read_bytes())
ACTS = {item["nreg"]: item for item in REGISTER["acts"]}
SOURCES = {item["id"]: item for item in REGISTER["documents"]}
CUTOFF = date(2026, 12, 14)
VERSIONS = {
    "1591-20": "2026-06-26", "v0163500-22": "2026-10-23", "v0162500-18": "2019-10-02",
    "851-15": "2023-12-31", "2155-19": "2024-12-18", "z0959-17": "2026-05-24",
    "z0487-26": "2026-03-25", "z0243-14": "2013-11-29", "2297-17": "2025-06-14",
    "1089-20": "2026-10-23", "996-14": "2026-04-01",
}


def digest(data):
    return sha256(data).hexdigest()


def manifest_digest(key):
    return digest(json.dumps(REGISTER[key], sort_keys=True, separators=(",", ":")).encode())


def test_legislation_and_guidance_inventory():
    assert REGISTER["as_of"] == CUTOFF.isoformat()
    assert len(REGISTER["acts"]) == len(ACTS) == 11 and set(ACTS) == set(VERSIONS)
    assert sum(len(a["history"]) for a in ACTS.values()) == 145
    assert {s for a in ACTS.values() for s in a["scope"]} == {f"21.{i}" for i in range(1, 7)}
    assert len(REGISTER["documents"]) == len(SOURCES) == 20
    assert set(SOURCES) == set(ACTS) | {
        "iban", "pain", "camt", "czo", "ca", "verify", "dps", "privatbank", "privat_api",
    }
    assert manifest_digest("acts") == "4e071040f562c341f47fe2405033c32c978c72434d7d9ffbdd343bc62ab0a0c1"
    assert manifest_digest("documents") == "ef5c43e3ea5eadb2e51ea5e666f8d15e2647c51649067cb2d1c60769978e4c54"
    controls = json.loads((DOCS / "phase20_sources/evidence.json").read_bytes())
    for item, original in zip(REGISTER["catalogs"], controls["catalogs"], strict=True):
        assert all(item[key] == original[key] for key in ("url", "member", "bytes", "sha256"))
    for link in REGISTER["links"]:
        path = (DOCS / link["file"]).resolve()
        assert path.is_relative_to(DOCS)
        assert digest(path.read_bytes()) == link["sha256"]
    assert SOURCES["996-14"]["sha256"] == digest((DOCS / "phase15_sources/d39062.htm").read_bytes())
    for previous in controls["html"]:
        if previous["nreg"] in SOURCES:
            assert SOURCES[previous["nreg"]]["sha256"] == previous["sha256"]


@pytest.mark.parametrize("key", sorted(VERSIONS))
def test_law_in_force_at_cutoff_and_dated_link(key):
    item = ACTS[key]
    card = item["card"].split("\t")
    assert card[1] == key and card[3] == "5" and item["points"] and item["scope"]
    versions = [row.split("\t") for row in item["history"]]
    assert all(r[1] == key for r in versions)
    # The first column records database activity, not the law's edition.
    days = [datetime.strptime(r[2], "%Y%m%d").date() for r in versions]
    current = max(t for t in days if t <= CUTOFF)
    assert current.isoformat() == item["edition"] == VERSIONS[key]
    assert current.strftime("%Y%m%d") == card[8]
    if key in {"1089-20", "1591-20"}:
        assert max(days) > CUTOFF
    url = f"https://zakon.rada.gov.ua/laws/show/{key}"
    assert item["url"] == url + "#Text"
    assert f"{url}/ed{card[8]}#Text" in RULES
    assert SOURCES[key]["url"] in {
        f"{url}/ed{card[8]}/print",
        f"https://data.rada.gov.ua/ogd/zak/perv/text/d{card[0]}.htm",
    }


def test_evidence_paths_publisher_scope_and_public_document_hashes():
    for url in re.findall(r"\]\(([^)]+)\)", RULES):
        parsed = urlparse(url)
        if parsed.scheme:
            assert parsed.scheme == "https"
            assert parsed.hostname.endswith(".gov.ua") or url in (
                SOURCES["privatbank"]["url"], SOURCES["privat_api"]["url"])
        else:
            local = (DOCS / parsed.path).resolve()
            assert local.is_relative_to(DOCS) and local.is_file()
    assert SOURCES["privatbank"]["url"] == "https://privatbank.ua/business/intehratsiya"
    assert SOURCES["privat_api"]["url"].startswith("https://docs.google.com/document/d/e/")
    assert SOURCES["privat_api"]["url"].endswith("/pub")
    assert SOURCES["dps"]["url"] == "https://cabinet.tax.gov.ua/help/api.html"
    for key, row in SOURCES.items():
        assert row["point"] and row["bytes"] > 1000 and re.fullmatch("[a-f0-9]{64}", row["sha256"])
        assert datetime.fromisoformat(row["retrieved_utc"]).date() == CUTOFF
        if key not in ACTS:
            assert row["url"] in RULES
        if key in {"iban", "pain", "camt"}:
            assert row["format"] == "PDF" and urlparse(row["url"]).hostname == "bank.gov.ua"
            continue
        assert row["format"] == "HTML" and re.fullmatch("[a-f0-9]{64}", row["index_sha256"])
        assert row["excerpts"]
        for excerpt in row["excerpts"]:
            part = excerpt["text"].encode("utf-8")
            assert 0 <= excerpt["start"] < excerpt["end_exclusive"] <= row["index_bytes"]
            assert excerpt["end_exclusive"] - excerpt["start"] == len(part)
            assert excerpt["sha256"] == digest(part)


def test_provider_profiles_are_distinct_from_statutory_acceptance():
    def excerpts(key):
        return " ".join(x["text"] for x in SOURCES[key]["excerpts"])

    assert all(name in excerpts("privat_api") for name in (
        "AUT_MY_ACC", "TRANTYPE", "CCY", "FL_REAL", "PR_PR", "DAT_OD", "3.0.0"))
    assert all(term in excerpts("dps") for term in ("/report", "contentBase64", "/kvt_by_id"))
    assert "друга квитанція не формується" in excerpts("z0959-17")
    assert "наявності другої квитанції" in excerpts("z0959-17")
    assert "через один місяць" in excerpts("z0487-26")
    assert "відокремлений" in excerpts("czo") and "CAdES" in excerpts("czo")
    assert "Ed25519" in RULES and "не встановлює статусу КЕП" in RULES

"""Dated NBU and Ministry records, validated offline. These tests do not fetch rates."""
from datetime import date, datetime, timedelta
from hashlib import sha256
import json
from pathlib import Path
from urllib.parse import urlparse

import pytest

DOCS = Path(__file__).resolve().parents[1] / "docs"
ROOT = DOCS / "phase18_sources"
EVIDENCE = json.loads((ROOT / "evidence.json").read_bytes())
ACTS, EDITIONS = EVIDENCE["catalogs"]
CARDS = {x.split("\t")[1]: x.split("\t") for x in ACTS["rows"]}
ITEMS = {item["nreg"]: item for item in EVIDENCE["entries"]}
CUTOFF = date(2026, 12, 14)
REGISTRY = json.loads((ROOT / EVIDENCE["register"]["metadata"]).read_bytes())
SAMPLE = json.loads((ROOT / "nbu_sample.json").read_bytes())


def digest(data):
    return sha256(data).hexdigest()


def iso(day):
    return date.fromisoformat(day)


def catalog(code):
    return sorted(last for _, key, last in (row.split("\t") for row in EDITIONS["rows"]) if key == code)


def test_dated_catalogs_and_source_hashes():
    prior = json.loads((DOCS / "phase15_sources/manifest.json").read_bytes())["retained"]
    assert iso(EVIDENCE["as_of"]) == CUTOFF
    assert len(ACTS["rows"]) == len(CARDS) == 26
    assert len(EDITIONS["rows"]) == len(set(EDITIONS["rows"])) == 151
    assert {row.split("\t")[1] for row in EDITIONS["rows"]} == CARDS.keys()
    for data, key, fingerprint in (
        (ACTS, "acts.tsv", "6d1e7ab290dd646bb4ceeae75bac62b7c268ed2cbbefe8a83f9eccf87214d32c"),
        (EDITIONS, "editions.tsv", "c6ee9f69900eb3d1e4077b41ad3f9499d517c6f963b0e68ae6af600a9f1d88ad"),
    ):
        assert data["url"] == prior[key]["url"]
        assert data["member"] == prior[key]["member"]
        assert data["sha256"] == prior[key]["source_sha256"]
        assert data["bytes"] == prior[key]["source_bytes"]
        assert digest("\n".join(data["rows"]).encode()) == fingerprint
    for code, card in CARDS.items():
        current = [v for v in catalog(code) if iso(v) <= CUTOFF]
        assert card[-1] == max(current)


def test_register_comes_from_the_same_verified_archive_as_the_shared_sources():
    record = EVIDENCE["register"]
    assert record["archive_sha256"] == REGISTRY["archive"]["sha256"]
    assert record["snapshot"] == REGISTRY["snapshot"] == "2026-12-06"
    assert record["version"] == REGISTRY["version"] == 342
    assert record["license"] == REGISTRY["license"]
    assert record["resource"] == REGISTRY["resource"]
    assert len(EVIDENCE["entries"]) == len(ITEMS) == 23
    assert set(CARDS) - ITEMS.keys() == {"996-14", "z0892-99", "z1557-11"}
    assert sum(len(row["excerpts"]) for row in ITEMS.values()) == 48
    assert digest(json.dumps(EVIDENCE["entries"], sort_keys=True).encode()) == (
        "58f14fd1c0b42b110a256059d730fe8da0ec04ebe3d186f504230a7242b6b7cf"
    )


@pytest.mark.parametrize("code", sorted(ITEMS))
def test_original_record_and_verbatim_utf8_ranges(code):
    item = ITEMS[code]
    assert item["url"] == f"https://zakon.rada.gov.ua/laws/show/{code}#Text"
    assert item["register_number"] == CARDS[code][6].split(":")[-1]
    state = int(CARDS[code][3])
    assert item["recorded_status"] == {
        0: "Чинний", 1: "Втратив чинність", 2: "Не набрав чинності", 5: "Чинний",
    }[state]
    for part, name in (("card", "cards"), ("original", "texts")):
        row = item[part]
        assert len(bytes.fromhex(row["sha256"])) == 32
        assert 0 <= row["start"] < row["end_exclusive"] <= REGISTRY[name]["xml"]["bytes"]
    for clip in item["excerpts"]:
        text = clip["text"].encode("utf-8")
        assert item["original"]["start"] <= clip["start"] < clip["end_exclusive"] <= item["original"]["end_exclusive"]
        assert len(text) == clip["end_exclusive"] - clip["start"]
        assert clip["point"] and digest(text) == clip["sha256"]


def test_reporting_and_transaction_currency_preconditions():
    law = EVIDENCE["law"]
    body = (ROOT / law["path"]).read_bytes()
    assert digest(body) == law["sha256"] == "b553584f38d87f30a8304387483a475afc1c8c21a54e7c305cebe8050e4159f2"
    assert all(f'name="{a}"' in body.decode() for a in law["anchors"])
    assert "фінансову звітність у грошовій одиниці України" in body.decode()
    assert "по кожній іноземній валюті окремо" in body.decode()
    assert catalog("z0515-00") == [
        "20000810", "20001211", "20021210", "20120110", "20130809",
        "20140819", "20201103", "20230217", "20241105",
    ]
    assert iso(catalog("z0515-00")[-1]) == iso(EVIDENCE["posting_from"]) == date(2024, 11, 5)
    assert catalog("z0893-99")[-4:] == ["20240223", "20241213", "20251223", "20261120"]
    assert catalog("z0336-13")[-4:] == ["20240103", "20250306", "20251223", "20270101"]
    assert EVIDENCE["deferred"][0]["start"] == "2027-01-01"
    assert CARDS["z0336-13"][-1] == "20251223"


def test_nbu_transition_uses_commencement_instead_of_adoption_or_archive_status():
    assert CARDS["v0148500-19"][3] == "5"  # Resolution survives separately from its former regulation.
    assert CARDS["v0125500-26"][5] == "70:20261102:125"
    windows = EVIDENCE["rate_windows"]
    assert [row["start"] for row in windows] == ["2024-11-05", "2025-03-31", "2026-11-04"]
    assert [row["source"] for row in windows] == ["nbu148b", "nbu148", "nbu125"]
    start = iso(EVIDENCE["posting_from"])
    for row in windows:
        assert row["edition"] in catalog(row["act"])
        assert iso(row["edition"]) <= iso(row["start"]) == start <= iso(row["through"])
        assert EVIDENCE["files"][row["source"]]["url"].endswith(".pdf")
        start = iso(row["through"]) + timedelta(days=1)
    assert start == CUTOFF + timedelta(days=1)
    assert EVIDENCE["deferred"][1]["start"] == "2027-02-01"
    assert all(iso(row["start"]) > CUTOFF for row in EVIDENCE["deferred"])


def test_official_nbu_response_dates_and_nominals_are_traceable():
    files = EVIDENCE["files"]
    assert digest(json.dumps(files, sort_keys=True).encode()) == (
        "4f26ada18b608128e7c835c6b9fa2918d32353d1e4a4fb4de501b1b234a51b68"
    )
    for source in files.values():
        u = urlparse(source["url"])
        assert u.scheme == "https" and u.hostname in {"bank.gov.ua", "european-union.europa.eu"}
        assert datetime.fromisoformat(source["retrieved_utc"]).date() <= CUTOFF
        assert len(bytes.fromhex(source["sha256"])) == 32
        assert source["bytes"] > 4000
    assert files["rates_data"]["sha256"] == SAMPLE["documentation_sha256"]
    assert files["rates_data"]["url"] == SAMPLE["documentation"]
    assert files["api"]["url"] == SAMPLE["api"]
    values = {}
    for entry in SAMPLE["samples"]:
        assert digest(entry["raw"].encode()) == entry["sha256"]
        row, = json.loads(entry["raw"])
        assert row["cc"] == entry["code"]
        day = iso(entry["day"])
        assert datetime.strptime(row["exchangedate"], "%d.%m.%Y").date() == day
        values[row["cc"], day] = row["units"]
    for code in ("USD", "EUR"):
        assert values[code, date(2019, 12, 27)] == 100
        assert values[code, date(2019, 12, 28)] == values[code, CUTOFF] == 1

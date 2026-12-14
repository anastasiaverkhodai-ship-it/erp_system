"""Verify the dated management accounting evidence without HTTP, ERP imports or a database."""
import csv
from datetime import date, datetime
from hashlib import sha256
import json
from pathlib import Path
import re
from urllib.parse import urlsplit

import pytest


ROOT = Path(__file__).resolve().parents[1]
SOURCES = ROOT / "docs" / "phase15_sources"
INDEX = json.loads((SOURCES / "manifest.json").read_text(encoding="utf-8"))
CUTOFF = date(2026, 12, 14)
DOCS = {
    # Rada card ID, adoption number, state code, latest edition on the cutoff.
    "996-14": ("39062", "996-XIV", 5, "20260401"),
    "z0336-13": ("395549", "73", 5, "20251223"),
    "z0860-99": ("47543", "290", 0, "20201103"),
    "z0027-00": ("49818", "318", 0, "20201103"),
    "z0892-99": ("48940", "291", 0, "20220729"),
    "z0893-99": ("48954", "291", 0, "20261120"),
}


def _rows(name):
    with (SOURCES / name).open(encoding="utf-8", newline="") as stream:
        return list(csv.DictReader(stream, delimiter="\t"))


def _edition(key, at):
    dates = [row["ed"] for row in _rows("editions.tsv") if row["nreg"] == key]
    assert dates == sorted(set(dates))
    return max(ed for ed in dates if datetime.strptime(ed, "%Y%m%d").date() <= at)


def test_management_only_official_registry_extracts_and_original_law_are_retained():
    assert date.fromisoformat(INDEX["as_of"]) == CUTOFF
    assert INDEX["official_index"] == "https://www.mof.gov.ua/uk/nacionalni-polozhennja1"
    files = INDEX["retained"]
    assert set(files) == {"acts.tsv", "states.tsv", "editions.tsv", "d39062.htm"}
    for name, metadata in files.items():
        raw = (SOURCES / name).read_bytes()
        assert len(raw) == metadata["bytes"] > 0
        assert sha256(raw).hexdigest() == metadata["sha256"]
        assert datetime.fromisoformat(metadata["retrieved_utc"]).date() == CUTOFF
        assert metadata["source_bytes"] > 0 and re.fullmatch("[0-9a-f]{64}", metadata["source_sha256"])
        for url in (metadata["url"], metadata["catalog"]):
            parsed = urlsplit(url)
            assert parsed.scheme == "https" and parsed.netloc == "data.rada.gov.ua"
    law = files["d39062.htm"]
    assert law["url"] == "https://data.rada.gov.ua/ogd/zak/perv/text/d39062.htm"
    assert law["source_bytes"] == law["bytes"] and law["source_sha256"] == law["sha256"]
    assert law["sha256"] == "b553584f38d87f30a8304387483a475afc1c8c21a54e7c305cebe8050e4159f2"
    assert files["acts.tsv"]["member"] == "doc.txt"
    assert files["editions.tsv"]["member"] == "doc-update.txt"


@pytest.mark.parametrize("key", DOCS)
def test_management_card_status_and_as_of_version_are_not_inferred_from_modified_timestamp(key):
    expected_id, number, status, edition = DOCS[key]
    [card] = [row for row in _rows("acts.tsv") if row["nreg"] == key]
    [item] = [act for act in INDEX["acts"] if act["nreg"] == key]
    assert card["id"] == expected_id
    assert card["adoption"].split(":")[-1] == number
    assert int(card["stan"]) == status == item["stan"]
    assert _edition(key, CUTOFF) == card["ed"] == item["ed"] == edition
    assert item["edition_url"] == f"https://zakon.rada.gov.ua/laws/show/{key}/ed{edition}#Text"
    assert item["retained_full_text"] == ("d39062.htm" if key == "996-14" else None)
    assert item["future"] == (["20270101"] if key == "z0336-13" else [])


def test_management_prior_future_and_unknown_registry_status_are_distinct():
    states = {row["code"]: row["name"] for row in _rows("states.tsv")}
    assert states["0"] == "Не визначено" and states["5"] == "Чинний"
    assert len(INDEX["acts"]) == len(_rows("acts.tsv")) == 6
    editions = _rows("editions.tsv")
    assert len(editions) == 113 and set(row["nreg"] for row in editions) == DOCS.keys()
    assert _edition("996-14", date(2026, 3, 31)) == "20260101"
    assert _edition("996-14", date(2026, 4, 1)) == "20260401"
    assert _edition("z0893-99", date(2026, 11, 19)) == "20251223"
    assert _edition("z0893-99", date(2026, 11, 20)) == "20261120"
    assert _edition("z0336-13", date(2026, 12, 31)) == "20251223"
    assert _edition("z0336-13", date(2027, 1, 1)) == "20270101"


def test_management_local_references_and_statutory_bases():
    notes = (ROOT / "docs" / "phase15_rules.md").read_text(encoding="utf-8")
    law = (SOURCES / "d39062.htm").read_text(encoding="utf-8")
    for link in re.findall(r"\]\(([^)]+)\)", notes):
        if link.startswith("https://"):
            continue
        file, _, anchor = link.partition("#")
        target = (ROOT / "docs" / file).resolve(strict=True)
        assert target.is_relative_to(ROOT) and target.is_file()
        if anchor:
            assert target == SOURCES / "d39062.htm" and f'name="{anchor}"' in law
    assert "№ 4791-IX" in law
    for anchor, topic in {
        "n13": "управлінський", "n47": "чистий дохід", "n89": "нарахування",
        "n134": "управлінського", "n135": "аналітичного обліку", "n157": "первинні документи",
        "n174": "синтетичного обліку", "n179": "звітному періоді",
    }.items():
        assert f"d39062.htm#{anchor}" in notes
        assert topic in law.split(f'name="{anchor}"', 1)[1].split("</p>", 1)[0]


def _justice():
    metadata = INDEX["justice_extract"]
    assert metadata["path"] == "justice.json"
    raw = (SOURCES / metadata["path"]).read_bytes()
    assert len(raw) == metadata["bytes"]
    assert sha256(raw).hexdigest() == metadata["sha256"]
    return json.loads(raw)


def test_justice_extract_is_attributed_to_the_exact_archive_and_historical_xml():
    data = _justice()
    assert data["publisher"] == INDEX["justice_extract"]["authority"] == "Міністерство юстиції України"
    assert data["version"] == 342 and data["snapshot"] == "2026-12-06"
    assert date.fromisoformat(data["snapshot"]) <= datetime.fromisoformat(data["published"]).date() <= CUTOFF
    assert datetime.fromisoformat(data["retrieved_utc"]).date() == CUTOFF
    assert data["historical_texts_not_consolidated"] is True and data["archive"]["retained"] is False
    assert data["license"] == "https://creativecommons.org/licenses/by/4.0/"
    for name in ("download_url", "resource"):
        url = urlsplit(data[name])
        assert url.scheme == "https" and url.netloc == "data.gov.ua"
        assert "/resource/5616dd04-949a-489c-8efc-54004293b238" in url.path
    assert data["archive"]["sha256"] == "4c2b2789aef75b54ec2fe9715970a90d9cf4a8ab11521aea0e6fcf2a86ef401f"
    assert data["cards"]["xml"]["sha256"] == "006db2877df20db4f4334ed674e6b2a246451eb73c9707a35c2bf403efb42f26"
    assert data["texts"]["xml"]["sha256"] == "76648bcb2240d616497e061669d3e667ccb0dc99d05c15857363484cb6fcc7d9"
    assert data["texts"]["xml"]["documents"] == 145847
    assert data["resource"] in (ROOT / "docs" / "phase15_rules.md").read_text(encoding="utf-8")


def test_justice_card_and_text_ranges_are_unique_and_excerpt_hashes_match_exact_utf8_bytes():
    data = _justice()
    entries = data["entries"]
    assert len(entries) == INDEX["justice_extract"]["records"] == 11
    assert sum(len(row["excerpts"]) for row in entries) == INDEX["justice_extract"]["excerpts"] == 26
    for target, origin in [("card", "cards"), ("document", "texts")]:
        end = 0
        for row in sorted(entries, key=lambda x: x[target]["start"]):
            part = row[target]
            assert end <= part["start"] < part["end_exclusive"] <= data[origin]["xml"]["bytes"]
            assert re.fullmatch("[0-9a-f]{64}", part["sha256"])
            end = part["end_exclusive"]
    for row in entries:
        previous = row["document"]["start"]
        for item in row["excerpts"]:
            raw = item["text"].encode("utf-8")
            assert previous <= item["start"] < item["end_exclusive"] <= row["document"]["end_exclusive"]
            assert len(raw) == item["end_exclusive"] - item["start"]
            assert sha256(raw).hexdigest() == item["sha256"]
            previous = item["end_exclusive"]


def test_justice_status_is_independent_of_rada_status_and_resolves_order_291_by_registration():
    by_law = {row["nreg"]: row for row in _justice()["entries"]}
    for card in _rows("acts.tsv"):
        key = card["nreg"]
        if key == "996-14":
            continue
        detail = by_law[key]
        assert detail["issuer"] == "Міністерство фінансів України"
        assert detail["order"] == card["adoption"].split(":")[-1]
        assert datetime.strptime(detail["adopted"], "%d.%m.%Y").strftime("%Y%m%d") == card["adoption"].split(":")[1]
        assert detail["registration"] == card["registration"].split(":")[-1]
        assert detail["status"] == "Чинний"
    plan, instructions = by_law["z0892-99"], by_law["z0893-99"]
    assert plan["code"] == instructions["code"] == "13383/1999"
    assert plan["registration"] == "892/4185" and instructions["registration"] == "893/4186"


def test_justice_amendments_keep_historical_wording_separate_from_later_rules():
    entries = {row["nreg"]: row for row in _justice()["entries"]}

    def fragments(key):
        return " ".join(x["text"] for x in entries[key]["excerpts"])

    assert "знижок" in fragments("z1242-13") and "повернутих" in fragments("z1242-13")
    assert "фактичної потужності" in fragments("z0027-00") and "нормальній" in fragments("z0027-00")
    assert 'рахунки 23 "Виробництво" та 90' in fragments("z0893-99")
    assert 'рахунок 85 "Інші затрати" виключити' in fragments("z0779-22")
    for amendment, target in [("z1020-20", "z0860-99"), ("z1020-20", "z0027-00"),
                              ("z0779-22", "z0892-99"), ("z1471-26", "z0893-99")]:
        published = datetime.strptime(entries[amendment]["publication"].split("#")[1], "%d.%m.%Y")
        assert published.strftime("%Y%m%d") == _edition(target, CUTOFF)
    assert "Клас 1." in fragments("z1471-26") and "з дня його офіційного опублікування" in fragments("z1471-26")

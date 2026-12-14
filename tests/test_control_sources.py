"""Check dated sources for internal controls without requiring online services or a database."""
from datetime import date
from hashlib import sha256
import json
from pathlib import Path
import re
from urllib.parse import urlparse

import pytest


DOCS = Path(__file__).resolve().parents[1] / "docs"


def load(block, name="evidence.json"):
    return json.loads((DOCS / f"phase{block}_sources" / name).read_bytes())


DATA = load(20)
ACTS = {r["nreg"]: r for r in DATA["acts"]}
CUT = date(2026, 12, 14)
TREASURY = load(17)
REPORTS = load(19)
HISTORY = [
    *DATA["history_supplement"],
    *(DOCS / "phase15_sources/editions.tsv").read_text(encoding="utf-8").splitlines()[1:],
    *TREASURY["catalogs"][1]["rows"],
    *REPORTS["catalogs"][1]["rows"],
]


def digest(value):
    return sha256(value).hexdigest()


def check_clip(clip, lower, upper):
    content = clip["text"].encode("utf-8")
    assert lower <= clip["start"] < clip["end_exclusive"] <= upper
    assert len(content) == clip["end_exclusive"] - clip["start"]
    assert clip["sha256"] == digest(content) and clip["point"]


def test_control_references_are_local_or_public_authorities():
    assert DATA["as_of"] == CUT.isoformat()
    assert len(ACTS) == len(DATA["acts"]) == 10
    assert set(ACTS) == {"996-14", "1591-20", "2755-17", "2297-17", "v1_02715-14", "v0163500-22",
                         "v0148500-17", "z0168-95", "z0323-23", "z1386-26"}
    assert {k for a in ACTS.values() for k in a["scope"]} == {f"20.{i}" for i in range(1, 6)}
    for link in DATA["links"]:
        path = (DOCS / link["file"]).resolve()
        assert path.is_relative_to(DOCS) and digest(path.read_bytes()) == link["sha256"]
    for info, report_info in zip(DATA["catalogs"], REPORTS["catalogs"], strict=True):
        assert info == {k: report_info[k] for k in info}
    rules = (DOCS / "phase20_rules.md").read_text(encoding="utf-8")
    for url in re.findall(r"\]\(([^)]+)\)", rules):
        parsed = urlparse(url)
        if parsed.scheme:
            assert parsed.scheme == "https" and parsed.hostname.endswith(".gov.ua")
        else:
            local = (DOCS / parsed.path).resolve()
            assert local.is_relative_to(DOCS) and local.is_file()
            if parsed.fragment:
                assert f'name="{parsed.fragment}"' in local.read_text(encoding="utf-8")


@pytest.mark.parametrize("key", sorted(ACTS))
def test_control_edition_uses_legislative_date_not_publication_metadata(key):
    item = ACTS[key]
    card = item["card"].split("\t")
    assert card[1] == key and item["points"]
    assert card[3] == ("0" if key in {"v1_02715-14", "z0168-95"} else "5")
    rows = sorted([s for s in HISTORY if s.split("\t")[1] == key], key=lambda s: s.split("\t")[2])
    assert len(rows) == item["history_rows"]
    assert digest(("\n".join(rows)+"\n").encode()) == item["history_sha256"]
    dated = [(s, date.fromisoformat(s.split("\t")[2])) for s in rows]
    selected = [(s, d) for s, d in dated if d <= CUT][-1]
    assert selected == (item["edition_row"], date.fromisoformat(item["edition"]))
    assert date.fromisoformat(card[8]) == selected[1]
    assert [s for s, d in dated if d > CUT] == item["later_rows"]
    assert item["url"] == f"https://zakon.rada.gov.ua/laws/show/{key}#Text"


def test_html_evidence_uses_bytes_and_identifies_data_handling_rules():
    refs = {item["nreg"]: item for item in DATA["html"]}
    assert set(refs) == {"996-14", "1591-20", "2297-17", "v1_02715-14"}
    law = (DOCS / "phase15_sources/d39062.htm").read_bytes()
    assert refs["996-14"]["sha256"] == digest(law)
    assert refs["1591-20"]["sha256"] == TREASURY["law"]["source_sha256"]
    assert refs["2297-17"]["sha256"] == "29e1696fd608f12b7b3da6d33e60c379c2111dae93f92fb878809874c7e0f438"
    assert refs["v1_02715-14"]["sha256"] == "e64f7349198fca80734921c756a405f757208bf99e09c219682860ec0413063c"
    for key, info in refs.items():
        assert urlparse(info["url"]).hostname in {"data.rada.gov.ua", "ombudsman.gov.ua"}
        for excerpt in info["excerpts"]:
            check_clip(excerpt, 0, info["bytes"])
            if key == "996-14":
                assert law[excerpt["start"]:excerpt["end_exclusive"]].decode() == excerpt["text"]
                assert excerpt["text"].encode() in law.splitlines()[excerpt["line"]-1]
    assert {c["point"] for c in refs["v1_02715-14"]["excerpts"]} == {"3.5", "3.7", "3.11", "3.12"}


def test_electronic_corrections_and_later_amendment_have_distinct_dates():
    archive = DATA["justice"]
    manifest = load(15, "justice.json")
    assert archive["archive_sha256"] == manifest["archive"]["sha256"]
    assert archive["member_sha256"] == manifest["texts"]["xml"]["sha256"]
    assert archive["member_bytes"] == manifest["texts"]["xml"]["bytes"]
    related = {e["nreg"]: e["original"] for e in REPORTS["entries"]}
    rows = {r["nreg"]: r for r in archive["records"]}
    assert set(rows) == {"z0168-95", "z0323-23", "z1386-26"}
    for key, row in rows.items():
        assert 0 < row["start"] < row["end_exclusive"] <= archive["member_bytes"]
        if key in related:
            assert all(row[field] == value for field, value in related[key].items())
        for part in row["excerpts"]:
            check_clip(part, row["start"], row["end_exclusive"])
    assert rows["z0323-23"]["sha256"] == "c52d08fb875e118b77c612a8c85d8f63d35a6e6ef0bca063e9b049a83a935681"
    assert {c["point"] for c in rows["z0323-23"]["excerpts"]} == {"4.1", "4.8", "4.9", "4.10", "4.11"}
    assert {"20230309", "20261030"} <= {r.split("\t")[2] for r in HISTORY if "\tz0168-95\t" in r}
    assert ACTS["z0323-23"]["edition"] == "2022-12-28"
    assert ACTS["z1386-26"]["edition"] == "2026-10-02"


def test_payment_sources_and_tax_retention():
    bank = {item["nreg"]: item for item in TREASURY["entries"]}
    assert {entry["nreg"] for entry in DATA["nbu"]} == {"v0148500-17", "v0163500-22"}
    for entry in DATA["nbu"]:
        prior = bank[entry["nreg"]]
        assert entry["effective"] == prior["effective"]
        assert entry["pdf"] == prior["nbu"]["pdf"]
        assert entry["source_sha256"] == prior["nbu"]["source_sha256"]
    tax = DATA["tax"]
    assert tax["nreg"] == "2755-17" and ACTS["2755-17"]["edition"] == "2026-12-13"
    assert {p["point"] for p in tax["excerpts"]} == {"44.3.2", "44.3", "44.4"}
    for p in tax["excerpts"]:
        assert re.fullmatch("[a-f0-9]{64}", p["paragraph_sha256"])
        check_clip(p, 0, p["paragraph_bytes"])

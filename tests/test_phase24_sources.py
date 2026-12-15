"""Offline cross-checks against retained source data, without importing or starting ERP."""
from datetime import date
from hashlib import sha256
import json
from pathlib import Path
import re
from urllib.parse import quote

import pytest


ROOT = Path(__file__).resolve().parents[1]
DOCS = ROOT / "docs"
RULES = (DOCS / "phase24_rules.md").read_text(encoding="utf-8")
CATALOG = (DOCS / "phase23_sources/evidence.json").read_bytes()
DATA = json.loads(CATALOG)
ACTS = {item["nreg"]: item for item in DATA["acts"]}


def editions(key, start, end):
    revisions = sorted(date.fromisoformat(line.split("\t")[2]) for line in ACTS[key]["history"])
    first, last = map(date.fromisoformat, (start, end))
    assert first <= last <= date.fromisoformat(DATA["as_of"])
    return [max(d for d in revisions if d <= first), *(d for d in revisions if first < d <= last)]


def test_catalogs_and_local_sources():
    assert sha256(CATALOG).hexdigest() == "06c98f2acb77af5ec92ff9bddf9e46724c07cb12a2c901d3e4b64b2e346adbe3"
    assert DATA["as_of"] == "2026-12-15"
    assert {item["file"]: item["sha256"] for item in DATA["catalogs"]} == {
        "doc.zip": "8ae0bf1f5357214048c7a8be7aeec64521a5eac55a64e2f9450affc747d001e0",
        "doc-update.zip": "975f154f9c5a8feed7d235be0336356d32bd0bb318eae24dfb2a26d16f989ab2",
    }
    law = (DOCS / "phase15_sources/d39062.htm").read_bytes()
    assert sha256(law).hexdigest() == ACTS["996-14"]["text"]["sha256"]
    for row in ACTS.values():
        if "record" in row:
            meta = row["record"]
            assert sha256((ROOT / meta["file"]).read_bytes()).hexdigest() == meta["file_sha256"]
    for path in re.findall(r"\]\(([^)]+)\)", RULES):
        if not path.startswith("https://"):
            assert (DOCS / path).is_file()
    for i, area in enumerate(("trade", "vat", "finance", "history"), 1):
        assert f"## 24.{i}." in RULES
        assert (ROOT / f"tests/test_phase24_{area}_postgresql.py").is_file()


@pytest.mark.parametrize("key,day,expected", [
    ("z0751-99", "20261112", "20230101"),
    ("z0860-99", "20261112", "20201103"),
    ("z0027-00", "20261112", "20201103"),
    ("z0892-99", "20261112", "20220729"),
    ("z0893-99", "20261112", "20251223"),
    ("z0893-99", "20261130", "20261120"),
    ("2755-17", "20260903", "20260531"),
    ("2755-17", "20260904", "20260531"),
    ("2755-17", "20260930", "20260917"),
    ("2755-17", "20261031", "20261027"),
    ("2755-17", "20261110", "20261101"),
    ("2755-17", "20261201", "20261128"),
    ("108/95-вр", "20260901", "20240824"),
    ("108/95-вр", "20261110", "20260923"),
    ("v0163500-22", "20261110", "20261023"),
    ("z0515-00", "20261130", "20241105"),
    ("z0336-13", "20261201", "20251223"),
    ("996-14", "20260331", "20260101"),
    ("996-14", "20260401", "20260401"),
    ("z0168-95", "20260401", "20230309"),
    ("z0168-95", "20261029", "20230309"),
    ("z0168-95", "20261030", "20261030"),
    ("z0168-95", "20261201", "20261030"),
])
def test_applicable_edition_and_guide_link(key, day, expected):
    assert editions(key, day, day) == [date.fromisoformat(expected)]
    assert f"https://zakon.rada.gov.ua/laws/show/{quote(key)}/ed{expected}#Text" in RULES


def test_midperiod_changes_are_not_backdated():
    assert editions("996-14", "20260101", "20260430") == [date(2026, 1, 1), date(2026, 4, 1)]
    assert editions("2755-17", "20260901", "20260930") == [date(2026, 5, 31), date(2026, 9, 17)]
    assert editions("108/95-вр", "20260901", "20261031") == [date(2024, 8, 24), date(2026, 9, 23)]
    assert editions("z0168-95", "20260901", "20261201") == [date(2023, 3, 9), date(2026, 10, 30)]
    assert ACTS["z1386-26"]["card"].split("\t")[5:7] == ["11:20261002:514", "60:20261015:1386/46780"]


def test_exchange_rate_effective_date_and_deferred_provisions():
    data = (DOCS / "phase18_sources/evidence.json").read_bytes()
    assert sha256(data).hexdigest() == "622e6ec04081cc1b4ec70fea379dd826e9cb174d3ce3d7bde3df2594c2fb2eb1"
    fx = json.loads(data)
    for day in ("2026-11-12", "2026-11-30", "2026-12-01"):
        row, = [r for r in fx["rate_windows"] if r["start"] <= day <= r["through"]]
        assert (row["act"], row["edition"], row["start"]) == ("v0125500-26", "20261102", "2026-11-04")
        pdf = fx["files"][row["source"]]
        assert pdf["sha256"] == "e3b48bcf1be890937bd8427ad836015ea8913cfede90c049de1face6518fc53a"
        assert pdf["url"] in RULES
    assert any("v0125500-26" in r["acts"] and r["start"] == "2027-02-01" for r in fx["deferred"])

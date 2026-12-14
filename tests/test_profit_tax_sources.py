"""Offline checks for the 2026 corporate income tax evidence, without ERP imports."""
import csv
import json
import re
from datetime import date, datetime
from hashlib import sha256
from pathlib import Path
from urllib.parse import urlsplit


ROOT = Path(__file__).resolve().parents[1]
PACKAGE = ROOT / "docs" / "phase14_sources"
MANIFEST = json.loads((PACKAGE / "manifest.json").read_text(encoding="utf-8"))
FORMS = {
    "J0100130": "Декларація", "J0110330": "ЦП", "J0110630": "АМ",
    "J0111330": "ПЗ", "J0111430": "ЗП", "J0111530": "ПН",
    "J0111630": "АВ", "J0111730": "ВП", "J0111830": "РІ",
    "J0112030": "ПП", "J0112830": "ТЦ", "J0114430": "КІК",
    "J0114830": "МПЗ", "J0114930": "МПЗ-З", "J0115030": "ДІЯ",
    "J0115930": "ЩАВ", "J0116030": "БД", "J0116530": "ЄП",
}


def local_file(path):
    resolved = path.resolve(strict=True)
    assert resolved.is_relative_to(ROOT) and resolved.is_file(), path
    return resolved


def verified_bytes(record):
    path = local_file(ROOT / record["path"])
    raw = path.read_bytes()
    assert len(raw) == record["bytes"] > 0, path
    assert sha256(raw).hexdigest() == record["sha256"], path
    return raw


def test_dps_form_set_and_pdf_integrity():
    declaration = MANIFEST["declaration"]
    assert declaration["nreg"] == "z1415-15"
    assert declaration["legal_entity_id"] == "J0100130"
    assert declaration["electronic_from"] == "2026-10-01"
    assert declaration["first_regular_period"] == "2026-01-01/2026-09-30"
    assert declaration["forms_type"] == "official_blank_pdf"
    forms = declaration["forms"]
    assert len(forms) == len(FORMS)
    assert {row["id"]: row["name"] for row in forms} == FORMS
    assert {path.stem for path in (PACKAGE / "forms").glob("*.pdf")} == set(FORMS)
    fingerprint = sha256()
    for row in sorted(forms, key=lambda item: item["id"]):
        code = row["id"]
        assert row["path"] == f"docs/phase14_sources/forms/{code}.pdf"
        assert row["url"] == f"https://cabinet.tax.gov.ua/ws/api/public/forms/pdf/{code}"
        assert datetime.fromisoformat(row["retrieved_at"]).date().isoformat() <= MANIFEST["as_of"]
        assert row["pages"] > 0
        pdf = verified_bytes(row)
        assert pdf.startswith(b"%PDF-") and pdf.rstrip().endswith(b"%%EOF"), code
        fingerprint.update(f"{code} {row['sha256']}\n".encode("ascii"))
    # Pin the independently checked set even if both a PDF and its manifest row change.
    assert fingerprint.hexdigest() == "d1dc6ac005c405fb8b564c50b158ba92187089a8b0f21654c358f3e510158b01"


def test_vru_editions_match_local_extract():
    assert MANIFEST["path_base"] == "repository_root"
    assert MANIFEST["as_of"] == "2026-12-14"
    excerpt = verified_bytes(MANIFEST["editions"]["excerpt"]).decode("utf-8")
    rows = list(csv.DictReader(excerpt.splitlines(), delimiter="\t"))
    acts = MANIFEST["acts"]
    codes = {"2755-17", "z1415-15", "z0892-99", "z0893-99", "z0288-00", "z0047-01"}
    assert len(acts) == len(codes)
    assert {a["nreg"] for a in acts} == {row["nreg"] for row in rows} == codes
    for act in acts:
        code = act["nreg"]
        days = [datetime.strptime(r["ed"], "%Y%m%d").date() for r in rows if r["nreg"] == code]
        assert days == sorted(set(days))
        assert sum(d.year < 2026 for d in days) == 1
        assert days[-1] == date.fromisoformat(act["edition"]) <= date.fromisoformat(MANIFEST["as_of"])
        assert act["url"] == f"https://zakon.rada.gov.ua/laws/show/{code}"
        assert act["edition_url"] == f"https://data.rada.gov.ua/laws/show/{code}/ed{days[-1]:%Y%m%d}"


def test_retained_tax_code_and_exact_byte_ranges():
    code = MANIFEST["tax_code"]
    assert code["nreg"] == "2755-17" and code["range_unit"] == "zero_based_bytes"
    raw = verified_bytes(code)
    assert b"<b>28.11.2026</b>" in raw
    fragments = code["selected_fragments"]
    assert len(fragments) == len({row["anchor"] for row in fragments.values()}) == 18
    assert {"134.1.1", "136.1", "137.4", "138.1", "138.2", "140.6"} <= fragments.keys()
    for label, row in fragments.items():
        start, end = row["start"], row["end_exclusive"]
        assert 0 <= start < end <= len(raw), label
        portion = raw[start:end]
        assert portion.startswith(f'<a name="{row["anchor"]}"></a>'.encode("ascii")), label
        assert sha256(portion).hexdigest() == row["sha256"], label


def test_source_links_and_chart_references():
    for url in MANIFEST["references"].values():
        parts = urlsplit(url)
        assert parts.scheme == "https" and parts.hostname.endswith(".gov.ua"), url
    accounts = set()
    for ref in MANIFEST["local_chart_references"]:
        source = local_file(ROOT / ref["path"]).read_text(encoding="utf-8")
        for code in ref["accounts"]:
            assert re.search(rf'''\bcode\s*=\s*["']{code}["']''', source), code
            accounts.add(code)
    assert accounts == {"79", "98", "641"}
    readme = (PACKAGE / "README.md").read_text(encoding="utf-8")
    for href in re.findall(r"\]\(([^)]+)\)", readme):
        if not urlsplit(href).scheme:
            local_file(PACKAGE / href)

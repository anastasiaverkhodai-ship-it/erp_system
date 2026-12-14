"""Offline byte and provenance checks for the retained DPS form schemas."""
import csv
from hashlib import sha256
import json
from pathlib import Path
import re
from xml.etree import ElementTree as ET
from zlib import crc32

import pytest


ROOT = Path(__file__).resolve().parents[1]
FORMS = ROOT / "app/data/profit_tax_forms/2026"
DOCS = ROOT / "docs/phase14_sources"
METADATA = json.loads((FORMS / "manifest.json").read_bytes())
NS = "{http://www.w3.org/2001/XMLSchema}"
SCHEMAS = sorted(f"J01{sub}{rev}.xsd" for sub in ("001", "106", "118") for rev in (29, 30))
FILE_BASE = "https://tax.gov.ua/data/material/000/357/453385/"


def _check(path, meta):
    payload = path.read_bytes()
    assert len(payload) == meta["bytes"]
    assert sha256(payload).hexdigest() == meta["sha256"]
    assert payload.count(b"\n") == payload.count(b"\r\n") > 0
    return payload


def _root(data):
    assert b'encoding="windows-1251"' in data[:80]
    assert b"<!DOCTYPE" not in data and b"<!ENTITY" not in data
    root = ET.fromstring(data.decode("cp1251"))
    assert root.tag == NS + "schema"
    assert not root.findall(NS + "import") and not root.findall(NS + "redefine")
    return root


def test_source_archive_size_and_chain_of_custody():
    assert sha256((FORMS / "manifest.json").read_bytes()).hexdigest() == (
        "f00a61782e6227cf7d0a663f25244851b2a38a058bf2be7b59ca0e91859f748b")
    assert METADATA["official_generation"] == "BLOCKED"
    assert METADATA["registry_url"] == "https://www.tax.gov.ua/data/material/000/006/58768/Forms_deklar.htm"
    archive = METADATA["sources"]["xsd_all.arj"]
    assert archive["sha256"] == "9157d2fc575173e2f2d5b98f4b40013a93d5747611c1e88e0b26ee257a4d6ecb"
    assert archive["archive_bytes"] + archive["trailing_bytes"] == archive["bytes"] == 7570093
    assert archive["trailing_bytes"] == 61446 and archive["warnings"] == 1
    assert archive["members"] == 5465 and not archive["cryptographic_signature_verified"]
    assert not archive["retained_in_project"]
    for name, origin in METADATA["sources"].items():
        assert origin["url"] == FILE_BASE + name and origin["referrer"] == METADATA["registry_url"]
        assert origin["downloaded_utc"].startswith("2026-11-13T")
    forms = ROOT / "docs/normative_evidence/2026_11_13/forms"
    record = json.loads((forms / "dps_sources.json").read_bytes())
    proof = METADATA["phase13_corroboration"]["j0500111.arj"]
    assert proof["url"] == record["archive_url"]
    assert proof["sha256"] == record["archive_sha256"] == sha256((forms / "j0500111.arj").read_bytes()).hexdigest()


def test_common_types_is_the_retained_official_file():
    assert set(METADATA["files"]) == {p.name for p in FORMS.glob("*.xsd")} == {*SCHEMAS, "common_types.xsd"}
    common = _check(FORMS / "common_types.xsd", METADATA["sources"]["common_types.xsd"])
    assert common == _check(FORMS / "common_types.xsd", METADATA["files"]["common_types.xsd"])
    assert common == (ROOT / "app/data/payroll_forms/2026_11/common_types.xsd").read_bytes()
    assert not _root(common).findall(NS + "include")


@pytest.mark.parametrize("filename", SCHEMAS)
def test_exact_xml_identity_references_and_key_fields(filename):
    meta = METADATA["files"][filename]
    payload = _check(FORMS / filename, meta)
    assert meta["member"] == filename and meta["source"] == "xsd_all.arj"
    assert meta["crc32"] == f"{crc32(payload):08X}"
    root = _root(payload)
    assert [i.attrib for i in root.findall(NS + "include")] == [{"schemaLocation": "common_types.xsd"}]
    fields = root.findall(".//" + NS + "element")
    assert len(fields) == meta["element_count"]
    fixed = {e.get("name"): e.get("fixed") for e in fields if "fixed" in e.attrib}
    assert fixed == {"C_DOC": filename[:3], "C_DOC_SUB": filename[3:6], "C_DOC_VER": meta["version"]}
    assert meta["version"] == filename[6:8]
    names = {e.get("name") for e in fields}
    assert {"DECLAR", "DECLARHEAD", "DECLARBODY", "TIN"} <= names
    key_fields = {
        "001": {"R001G3", "R002G3", "R003G3", "R004G3", "R006G3", "R017G3", "R018G3", "R019G3"},
        "106": {"R00121G3"} | {f"R010{group}G{column}" for group in (4, 5, 6) for column in (3, 4, 5)},
        "118": {"R0111G3", "R0121G3", "R001G3", "R002G3", "R003G3"},
    }
    assert key_fields[fixed["C_DOC_SUB"]] <= names
    common = _root((FORMS / "common_types.xsd").read_bytes())
    defined = {e.get("name") for e in [*root, *common]
               if e.tag in (NS + "simpleType", NS + "complexType")}
    for schema in (root, common):
        for node in schema.iter():
            for attr in ("type", "base"):
                ref = node.get(attr)
                if ref and not ref.startswith("xs:"):
                    assert ref in defined


def test_public_registry_and_independent_copy_agree_for_18_identifiers():
    sources = METADATA["registry_csv"]
    for filename, meta in sources.items():
        assert meta["url"].startswith("https://data.gov.ua/dataset/") and meta["url"].endswith("/" + filename)
        _check(DOCS / "registry" / filename, meta)
    with (DOCS / "registry/reestr_form_2026-10-01_deklar.csv").open(encoding="utf-8", newline="") as src:
        reader = csv.DictReader(src)
        primary, = [r for r in reader if r["identifierForm"] == "J0100130"]
    with (DOCS / "registry/reestr_form_deklar_strukture.csv").open(encoding="utf-8", newline="") as src:
        columns = [r["name"] for r in csv.DictReader(src, delimiter=";")]
    assert columns == reader.fieldnames
    identifiers = {primary["identifierForm"], *(s.strip() for s in primary["perelikDodatkiv"].split(","))}
    pdf = json.loads((DOCS / "manifest.json").read_bytes())["declaration"]["forms"]
    assert len(identifiers) == 18 and identifiers == {entry["id"] for entry in pdf}
    results = METADATA["version_30_comparison"]
    assert set(results) == {code + ".xsd" for code in identifiers}
    for name, result in results.items():
        assert result["byte_identical"] is True and result["sha256"] == result["mirror_sha256"]
        assert re.fullmatch("[0-9a-f]{64}", result["sha256"]) and result["bytes"] > 0
        if name in METADATA["files"]:
            assert result["sha256"] == METADATA["files"][name]["sha256"]
    assert METADATA["edzv_1_34_9_0"]["purpose"] == "independent_byte_comparison_only"

"""Offline release handoff checks. They never record a human decision."""
import csv
import json
from pathlib import Path
import re

ROOT = Path(__file__).resolve().parents[1]
DOCS = ROOT / "docs"


def read(name):
    return (DOCS / name).read_text(encoding="utf-8-sig")


def decisions():
    with (DOCS / "release_decisions.csv").open(encoding="utf-8-sig", newline="") as stream:
        return list(csv.reader(stream, strict=True))


def test_template_leaves_real_observations_and_identity_blank():
    header, *rows = decisions()
    assert len(header) == len(set(header)) == 15
    assert header[5:12] == ["Збірка або SHA-256", "Середовище і підприємство", "Фактичний результат",
                           "Посилання на доказ", "Рішення", "Ім’я або робочий ідентифікатор", "Дата"]
    expected = [f"{group}{n:02}" for group, total in (("B", 5), ("A", 7), ("F", 2))
                for n in range(1, total + 1)]
    assert [r[0] for r in rows] == expected
    for row in rows:
        assert len(row) == len(header)
        assert all(cell.strip() and cell[0] not in "=+-@" for cell in row[:5])
        assert row[5:] == [""] * 10
        business = row[0].startswith("B") or row[0] == "F02"
        assert row[1] == ("Представник бізнесу" if business else "Бухгалтер")


def test_local_handoff_links():
    for name in ("release_acceptance.md", "release_rules.md", "release_training.md"):
        links = re.findall(r"\]\(([^)]+)\)", read(name))
        assert links
        for href in links:
            if href.startswith("https://"):
                continue
            path = (DOCS / href).resolve()
            assert path.is_relative_to(ROOT) and path.is_file(), (name, href)


def test_training_uses_existing_screen_labels():
    guide = read("release_training.md")
    ui = "\n".join(p.read_text() for p in (ROOT / "app/data").glob("desk*.js"))
    labels = set(re.findall("«([^»]+)»", guide))
    assert {"Мої права", "Замовлення", "Відомість", "Реєстр ПН і РК", "Журнал проводок"} <= labels
    assert not {name for name in labels if name not in ui}


def test_control_amounts_trace_to_prior_scenarios():
    matrix = {row[0]: row[3] for row in decisions()[1:]}
    for key, file, amounts in (
        ("B03", "trade", ["800,11", "125,02"]), ("B04", "trade", ["350,08", "510,15"]),
        ("A02", "trade", ["675,09", "1 020,30", "220,19"]), ("A03", "vat", ["72 грн", "60 грн", "12 грн"]),
        ("A04", "finance", ["10 000", "7 700", "7 000"]),
        ("A05", "finance", ["7 100", "6 900", "8 000,01"]), ("A06", "rules", ["1 450,03"]),
    ):
        for value in amounts:
            assert value in matrix[key] and value in read(f"phase24_{file}.md"), (key, value)
    prior = json.loads(read("phase24_checks.json"))
    assert prior["status"] == "TECHNICAL_PASS"
    for field in ("passed", "warnings"):
        assert f'{prior["result"][field]:,}'.replace(",", " ") in read("release_acceptance.md")


def test_legal_provenance_and_release_boundaries():
    guide = read("release_rules.md")
    source = json.loads(read("phase23_sources/evidence.json"))
    assert source["as_of"] == "2026-12-15" and "15.12.2026" in guide
    acts = {a["nreg"]: a for a in source["acts"]}
    records = source["catalogs"] + [a["text"] for a in acts.values() if "text" in a]
    assert len(records) == 6
    for record in records:
        assert record["url"] in guide and record["sha256"] in guide
        assert record["retrieved_utc"].startswith(source["as_of"])
    for key in ("996-14", "2297-17", "108/95-вр", "2755-17", "z0168-95"):
        assert acts[key]["url"] in guide
    order, = [a for a in json.loads(read("phase21_sources/evidence.json"))["acts"] if a["nreg"] == "z0959-17"]
    assert order["card"].split("\t")[8] == "20260524" and "z0959-17/ed20260524" in guide
    assert all(term in guide for term in ("205", "R12-H", "заблоковане", "192.1", "квитанцій"))

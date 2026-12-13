"""Convert the companion workbook into copies for the existing ERP checker.

No application imports, database, network, signature validation or approval write.
"""
import argparse
import csv
from datetime import date, timedelta
from hashlib import sha256
import io
import json
from pathlib import Path
import posixpath
import re
import sys
import xml.etree.ElementTree as ET
import zipfile


HERE = Path(__file__).resolve().parent
BASE = HERE / "return"
MANIFEST = "40afac02111c01a65b76089f5aefd3e0cfb4ab097e2225b789e76d278e9ea902"
RELEASE = "6fb897656e99b68144a918034be93978fca6f32c"
SHEETS = {
    "Поля": ("field_review.csv", "review_id", 205, {
        "D": "decision", "E": "applicable_from", "F": "applicable_through",
        "G": "legal_reason_and_exceptions", "H": "reviewer_ref", "I": "signed_decision_sha256",
    }),
    "R12-H": ("evidence_receipt.csv", "id", 7, {
        "D": "decision", "E": "assigned_owner_ref", "F": "issuer_authority_ref",
        "G": "private_archive_ref", "H": "document_sha256", "I": "scope_and_dates",
        "J": "verification_ref", "K": "reviewer_ref", "L": "signed_decision_sha256",
    }),
}


def require(condition, reason):
    if not condition:
        raise ValueError(reason)


def xml(archive, path):
    raw = archive.read(path)
    require(b"\x00" not in raw and b"<!DOCTYPE" not in raw.upper()
            and b"<!ENTITY" not in raw.upper(), "Недопустимий формат XML")
    return ET.fromstring(raw)


def content(element):
    return "".join(node.text or "" for node in element.findall(".//{*}t"))


def read_book(path):
    require(path.is_file() and path.stat().st_size <= 25_000_000, "Перевірте файл Excel")
    with zipfile.ZipFile(path) as book:
        names = book.namelist()
        require(len(set(names)) == len(names) and sum(x.file_size for x in book.infolist()) < 80_000_000,
                "Неоднозначний або завеликий архів")
        workbook = xml(book, "xl/workbook.xml")
        props = workbook.find("{*}workbookPr")
        require(props is None or props.get("date1904", "0").lower() in {"0", "false"},
                "Для цієї книги потрібна система дат Excel 1900")
        rels = xml(book, "xl/_rels/workbook.xml.rels")
        paths = {r.attrib["Id"]: r.attrib["Target"] for r in rels if r.get("TargetMode") != "External"}
        shared = []
        if "xl/sharedStrings.xml" in names:
            shared = [content(item) for item in xml(book, "xl/sharedStrings.xml").findall("{*}si")]
        records = {}
        for sheet in workbook.findall(".//{*}sheet"):
            name = sheet.attrib["name"]
            if name not in {*SHEETS, "Огляд"}:
                continue
            require(name not in records, "Повтор аркуша")
            ident = next(v for k, v in sheet.attrib.items() if k.endswith("}id"))
            part = posixpath.normpath(posixpath.join("xl", paths[ident])).lstrip("/")
            require(part.startswith("xl/worksheets/"), "Вкладення з невідомим типом")
            cells = {}
            for c in xml(book, part).findall(".//{*}sheetData/{*}row/{*}c"):
                addr = c.attrib["r"]
                m = re.fullmatch(r"([A-Z]+)(\d+)", addr)
                require(m, "Неочікувана адреса комірки")
                col, row = m[1], int(m[2])
                if name == "Огляд":
                    if addr not in {"C17", "C18"}:
                        continue
                elif row < 8 or col not in {"B", "C", "J", "K", *SHEETS[name][3]}:
                    continue
                require(addr not in cells and c.find("{*}f") is None
                        and c.get("t") not in {"e", "b"}, f"{name} {addr} очікує значення без формул")
                value = c.findtext("{*}v", "")
                if c.get("t") == "s":
                    require(value.isdigit() and int(value) < len(shared), f"{name} {addr}")
                    value = shared[int(value)]
                elif c.get("t") == "inlineStr":
                    value = content(c)
                elif value and c.get("t", "n") == "n" and name == "Поля" and col in {"E", "F"}:
                    require(re.fullmatch(r"\d+(\.0+)?", value), f"{name} {addr} не є датою")
                    serial = int(value.split(".")[0])
                    require(61 <= serial <= 2958465, f"{name} {addr} поза діапазоном дат")
                    value = (date(1899, 12, 30) + timedelta(days=serial)).isoformat()
                elif value and c.get("t") == "d" and name == "Поля" and col in {"E", "F"}:
                    value = value.removesuffix("T00:00:00")
                if name != "Огляд":
                    require(row <= 7 + SHEETS[name][2] or not value, f"{name} має додані записи")
                cells[addr] = value
            records[name] = cells
        require(set(records) == {"Огляд", *SHEETS}, "Бракує аркуша")
        return records


def convert(records):
    require(records["Огляд"].get("C17") == MANIFEST and records["Огляд"].get("C18") == RELEASE,
            "Невідповідна версія пакета або коду")
    package = {}
    manifest = (BASE / "review_manifest.json").read_bytes()
    require(sha256(manifest).hexdigest() == MANIFEST, "Змінено маніфест")
    package["review_manifest.json"] = manifest
    pins = json.loads((HERE / "template_hashes.json").read_bytes())
    for name, (filename, key, size, columns) in SHEETS.items():
        template = (BASE / filename).read_bytes()
        require(sha256(template).hexdigest() == pins[filename], "Змінено вихідний CSV")
        reader = csv.DictReader(io.StringIO(template.decode("utf-8-sig"), newline=""))
        by_key = {line[key]: line for line in reader}
        require(len(by_key) == size, "Помилковий обсяг матриці")
        cells = records[name]
        seen = set()
        for row in range(8, size + 8):
            ident = cells.get(f"B{row}", "")
            require(ident in by_key and ident not in seen, f"{name} B{row} ідентифікатор змінено або повторено")
            seen.add(ident)
            item = by_key[ident]
            if name == "Поля":
                for col, field in (("C", "label"), ("J", "candidate_sha256"), ("K", "form_code")):
                    require(cells.get(f"{col}{row}") == item[field], f"{name} {col}{row} не збігається з полем")
            else:
                require(cells.get(f"C{row}") == pins["evidence_titles"][ident],
                        f"{name} C{row} не збігається з позицією")
            for col, field in columns.items():
                addr = f"{col}{row}"
                value = cells.get(addr, "").strip()
                require(not value.startswith(("=", "+", "-", "@")), f"{name} {addr} перевірте введений текст")
                if field == "decision":
                    require(value in {"", "approve", "reject", "pending"}, f"{name} {addr} невідоме рішення")
                if value and field.startswith("applicable_"):
                    try:
                        require(date.fromisoformat(value).isoformat() == value, "ISO")
                    except ValueError:
                        raise ValueError(f"{name} {addr} потрібна дата YYYY-MM-DD") from None
                if value and field.endswith("_sha256"):
                    require(re.fullmatch("[0-9a-fA-F]{64}", value), f"{name} {addr} потрібен SHA-256")
                item[field] = value
            if name == "Поля" and item["applicable_through"]:
                require(item["applicable_from"] and item["applicable_through"] >= item["applicable_from"],
                        f"{name} E{row}–F{row} перевірте інтервал")
        stream = io.StringIO(newline="")
        writer = csv.DictWriter(stream, fieldnames=reader.fieldnames, lineterminator="\n")
        writer.writeheader()
        writer.writerows(by_key.values())
        package[filename] = stream.getvalue().encode("utf-8-sig")
    return package


def export(path, destination):
    files = convert(read_book(path))
    destination.mkdir(mode=0o700, exist_ok=False)
    for name, data in files.items():
        with (destination / name).open("xb") as stream:
            stream.write(data)


def main():
    parser = argparse.ArgumentParser(description="Робоча книга ERP → захищена копія CSV без активації правил")
    parser.add_argument("workbook", type=Path)
    parser.add_argument("new_directory", type=Path)
    args = parser.parse_args()
    try:
        export(args.workbook, args.new_directory)
    except FileExistsError:
        parser.exit(2, "Оберіть новий каталог. Наявний комплект збережено.\n")
    except ValueError as exc:
        parser.exit(2, f"Експорт зупинено. {exc}\n")
    except (OSError, KeyError, ET.ParseError, zipfile.BadZipFile, StopIteration, RuntimeError):
        parser.exit(2, "Експорт зупинено. Перевірте формат, аркуші та каталог.\n")
    print("Копію підготовлено для check_phase13_review_return.py. Підписи й рішення не засвідчено.")


if __name__ == "__main__":
    main()

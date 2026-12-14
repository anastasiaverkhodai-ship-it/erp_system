"""Projection contracts, exactness and untrusted business text in exports."""
import csv
from io import BytesIO, StringIO
from pathlib import Path
import re
from xml.etree import ElementTree as ET
from zipfile import ZipFile

import pytest
from pydantic import ValidationError

from app.api.v1.reports import REPORTS
from app.schemas.reports import FILTERS, Report
from app.services.management_analysis import ManagementError
from app.services.reports_common import metric, money, report, row
from app.services.reports_export import render
from app.services.reports_finance import _vat


def sample(text, count=1):
    values = dict(label=text, exact="1234567890123456.01", amount="-27.32", day="2026-01-31", missing=None)
    data = report([("label", "Покупець", "text"), ("exact", "Дохід", "money"), ("amount", "Зміна", "money"),
                   ("day", "Дата", "date"), ("missing", "Немає", "money")],
                  [row(values, {"Підстава": text}) for _ in range(count)], [metric("Сума", "-27.32")], [text])
    data.update(title="Контрольний звіт", start="2026-01-01", end="2026-01-31", company_name=text,
                filters=["Компанія №17"], hash="1"*64)
    return data


@pytest.mark.parametrize("text", ["=2+2", " +1", "\t@SUM(A1)", "\n-001", "\ufeff=1", "＝1", " -1", "@інфо"])
def test_csv_utf8_safe_roundtrip_and_signed_numbers(text):
    content = render(sample(text), "csv")
    assert content.startswith(b"\xef\xbb\xbf")
    header, data = list(csv.reader(StringIO(content.decode("utf-8-sig")), delimiter=";"))
    assert header[0] == "Покупець" and data == ["'"+text, "1234567890123456,01", "-27,32", "2026-01-31", ""]


@pytest.mark.parametrize("text", ["=2+3", "https://example.invalid", 'Покупець «Мрія»; "А"'])
def test_excel_no_formula_or_link_and_full_precision(text):
    with ZipFile(BytesIO(render(sample(text), "xlsx"))) as book:
        for i in ("1", "2"):
            blob = book.read(f"xl/worksheets/sheet{i}.xml")
            root = ET.fromstring(blob)
            assert not root.findall(".//{*}f") and not root.findall(".//{*}hyperlink")
        root = ET.fromstring(book.read("xl/worksheets/sheet1.xml"))
        assert root.find(".//{*}c[@r='C5']/{*}v").text == "-27.32"
        assert root.find(".//{*}c[@r='B5']").get("t") == "s"
        strings = "".join(ET.fromstring(book.read("xl/sharedStrings.xml")).itertext())
        assert text in strings and "1234567890123456.01" in strings


def test_paged_pdf_embeds_cyrillic_fonts_and_repeats_table():
    out = render(sample("Промислова група «Вектор»", 68), "pdf")
    assert out.startswith(b"%PDF-") and out.rstrip().endswith(b"%%EOF")
    assert len(re.findall(rb"/Type\s*/Page\b", out)) >= 3
    assert b"/ToUnicode" in out and b"/FontFile2" in out


def test_excel_refuses_to_truncate_source_text():
    with pytest.raises(ManagementError):
        render(sample("і"*32768), "xlsx")


def test_report_never_truncates_or_loses_a_column():
    with pytest.raises(ManagementError):
        report([("n", "Запис", "text")], [row({"n": "а"})]*10001, [])
    with pytest.raises(ManagementError):
        report([("n", "Запис", "text")], [row({"other": "б"})], [])
    assert money("-0.001") == "0.00" and money("0.005") == "0.01" and money(None) is None


def test_vat_credit_note_does_not_double_count_event_or_leak_tax_ids():
    from datetime import date
    control = dict(expected_vat="-20", posted_vat="-19.95")
    data = _vat(dict(
        register=[dict(document_date=date(2026, 1, 3), document_type="RK", document_number="77",
                       document_id=20, lines=[dict(line_id=88)], seller_vat_number="never-export-vat-id",
                       direction="output", taxable_base="-100", tax_amount="-20", registration_status="registered")],
        events=[dict(effective_date=date(2026, 1, 3), source_id=4, source_kind="return", direction="output",
                     taxable_base="-100", **control, difference="0.05", journal_ids=[6], documents=[])],
        totals=dict(output=control, input=dict(expected_vat=0, posted_vat=0)), issues=[{"code": "mismatch"}]))
    invoice, event = [x["values"] for x in data["rows"]]
    assert invoice["document"] == "-20.00" and invoice["expected"] is None
    assert event["document"] is None and event["difference"] == "0.05"
    assert [v["value"] for v in data["metrics"]] == ["-20.00", "-19.95", "0.00", "0.00"]
    assert "never-export-vat-id" not in str(data) and "mismatch" in data["warnings"][-1]


def test_catalog_uses_existing_permissions_and_guarded_periods():
    assert set(FILTERS) == set(REPORTS)
    seed = (Path(__file__).resolve().parents[1] / "scripts" / "seed_rbac.py").read_text()
    for kind, (_, _, required, _) in REPORTS.items():
        assert all(f'"{p}"' in seed for p in required)
        Report(kind=kind, start="2024-01-01", end="2024-12-31")
        with pytest.raises(ValidationError):
            Report(kind=kind, start="2024-01-01", end="2025-01-01")


@pytest.mark.parametrize("direction", ["input", "output"])
def test_full_vat_projection_from_register(direction):
    from test_vat_register import fixture, report as original
    data = _vat(original(fixture(direction)))
    document, event = [x["values"] for x in data["rows"]]
    assert document["document"] == event["posted"] == event["expected"] == "20.00"
    assert event["difference"] == "0.00"
    assert document["side"] == event["side"]
    assert len(data["warnings"]) == 1

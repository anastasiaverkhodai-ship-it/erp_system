"""Local-only package verification with real versioned XSD and synthetic snapshots."""
from copy import deepcopy
from datetime import date
from io import BytesIO
from pathlib import Path
import shutil
import subprocess
from xml.etree import ElementTree as ET
from zipfile import ZipFile

import pytest
from pydantic import ValidationError

from app.schemas.profit_tax_xml import XmlExport
from app.services import profit_tax_xml as xml
from app.services.profit_tax_report import build_report
from app.services.profit_tax_rules import ProfitTaxRuleError
from app.services.profit_tax_service import fingerprint
from test_profit_tax_report import _LOSS, _view


@pytest.fixture(autouse=True)
def clock(monkeypatch):
    monkeypatch.setattr(xml, "_today", lambda: date(2026, 12, 14))


def inputs(report, **changes):
    values = dict(report_digest=report["report_digest"], edrpou="01234567", kved="62.01",
                  address="Київ, <Тест> & Ко", zip_code="01001", authority_code="2650",
                  authority_name="Тестовий орган", director="Тестовий директор",
                  director_tax_id="1111111111", financials="interim",
                  financials_reference="Синтетичні форми ФЗ", filled_on="2026-04-03",
                  status="regular", number=1, sequence=0, confirmed=True)
    return XmlExport(**(values | changes))


def export(report, accepted=None, waiver=None, **changes):
    return xml.build_package(report, inputs(report, **changes), edrpou="01234567", accepted=accepted,
                             frequency="annual" if waiver else "quarterly", waiver=waiver)


def documents(data):
    with ZipFile(BytesIO(data)) as archive:
        assert archive.testzip() is None
        return {key[14:22]: ET.fromstring(archive.read(key)) for key in archive.namelist()}


def test_escaped_text_reproducibility_and_exact_header_without_links():
    report = build_report(_view())
    original = deepcopy(report)
    data, v = export(report, authority_code="0101")
    assert report == original and export(report, authority_code="0101") == (data, v)
    with ZipFile(BytesIO(data)) as archive:
        assert archive.namelist() == ["01010001234567J0100129100000000120320260101.xml"]
        raw = archive.read(archive.namelist()[0])
        assert raw.startswith(b'<?xml version="1.0" encoding="windows-1251"?>')
        assert b"&lt;" in raw and b"&amp;" in raw
        assert "Синтетичні" not in raw.decode("cp1251")
    doc = documents(data)["J0100129"]
    assert doc.find("DECLARHEAD/LINKED_DOCS") is None
    assert doc.findtext("DECLARHEAD/C_REG") == doc.findtext("DECLARHEAD/C_RAJ") == "1"
    assert doc.findtext("DECLARBODY/HLOC") == "Київ, <Тест> & Ко"
    assert doc.findtext("DECLARBODY/H01") == "1" and doc.find("DECLARBODY/H02") is None
    assert doc.findtext("DECLARBODY/HTIN") == "01234567"
    assert doc.findtext("DECLARBODY/HD11") == "1" and doc.find("DECLARBODY/HD12") is None
    assert doc.find("DECLARBODY/HZYP") is None and doc.find("DECLARBODY/R029G3") is None


@pytest.mark.parametrize("day,version", [("2026-09-30", "29"), ("2026-10-01", "30")])
def test_correction_uses_form_on_preparation_date_and_selected_revision(day, version):
    first, second = _view(change=_LOSS), _view(revision=2, asset=True)
    report = build_report(_view(revision=3), previous=second)
    params = dict(status="correction", sequence=2, receipt="Синтетична квитанція 2",
                  accepted_draft_id=first["id"], filled_on=day)
    with pytest.raises(ProfitTaxRuleError, match="69.38"):
        export(report, first, **params)
    data, actual = export(report, first, relief_confirmed=True, **params)
    assert actual == version
    body = documents(data)["J01001" + version].find("DECLARBODY")
    assert body.findtext("R029G3") == "900"
    assert body.findtext("H1KV") == body.findtext("H1KVP") == "1"
    assert body.findtext("HZY") == body.findtext("HZYP") == "2026"
    assert body.find("HD5") is None and body.find("R030G3") is None
    assert "квитанція" not in ET.tostring(body, encoding="unicode")


@pytest.mark.parametrize("kind,flags", [("small", {6, 7}), ("micro", {8, 9}), ("full", set(range(1, 6)))])
def test_simulate_annual_after_period_end_only(monkeypatch, kind, flags):
    view = _view(waiver=True, change=_LOSS)
    view["payload"]["input"]["waiver_source"] = "Рішення № 7-О від 15.01.2026"
    view["digest"] = fingerprint(view["payload"])
    report = build_report(view)
    params = dict(waiver=view["payload"]["input"]["waiver_source"], financials=kind, filled_on="2027-01-15")
    with pytest.raises(ProfitTaxRuleError, match="дату"):
        export(report, **params)
    monkeypatch.setattr(xml, "_today", lambda: date(2027, 1, 15))
    data, v = export(report, **params)
    files = documents(data)
    assert v == "30" and set(files) == {"J0100130", "J0111830"}
    body = files["J0100130"].find("DECLARBODY")
    assert body.findtext("H02") == body.findtext("HY") == "1"
    assert body.findtext("HJ2") == "1" and body.findtext("T2RXXXXG2S") == "Рішення № 7-О від 15.01.2026"
    assert body.find("T2RXXXXG2S").attrib == {"ROWNUM": "1"}
    assert {i for i in range(1, 10) if body.findtext(f"HF{i}") == "1"} == flags
    assert not body.findtext("H01") and not body.findtext("H1KV")


@pytest.mark.parametrize("kind,day,ok", [
    ("replacement", "2026-05-11", True), ("correction", "2026-05-11", False),
    ("replacement", "2026-05-12", False), ("correction", "2026-05-12", True),
])
def test_correction_deadline(kind, day, ok):
    old = _view()
    report = build_report(_view(asset=True, revision=2), previous=old)
    params = dict(filled_on=day, status=kind, sequence=1, accepted_draft_id=old["id"], receipt="Тест №1")
    if not ok:
        with pytest.raises(ProfitTaxRuleError, match="строку"):
            export(report, old, **params)
        return
    data, v = export(report, old, **params)
    assert v == "29" and set(documents(data)) == {"J0100129", "J0111829", "J0110629"}


@pytest.mark.parametrize("bad", [
    dict(authority_code="4444"), dict(director="Тест 🧾"), dict(filled_on="2026-03-31"),
    dict(filled_on="2026-12-15"), dict(financials="full"), dict(confirmed=False),
])
def test_invalid_or_unrepresentable_export_refused_without_personal_data(bad):
    with pytest.raises(ProfitTaxRuleError) as error:
        export(build_report(_view()), **bad)
    assert "1111111111" not in str(error.value) and "Тест" not in str(error.value)


@pytest.mark.parametrize("bad", [dict(number=2), dict(confirmed=1), dict(relief_confirmed=True),
                                  dict(accountant="Тест"), dict(receipt="Зайва квитанція"),
                                  dict(accountant="Тест", accountant_tax_id="1111111111")])
def test_requisites_fail_closed(bad):
    with pytest.raises(ValidationError):
        inputs(build_report(_view()), **bad)


@pytest.mark.parametrize("name", ["manifest.json", "J0110629.xsd", "common_types.xsd"])
def test_missing_or_changed_schema_aborts_entire_package(tmp_path, monkeypatch, name):
    local = tmp_path / "forms"
    shutil.copytree(xml._SCHEMAS, local)
    monkeypatch.setattr(xml, "_SCHEMAS", local)
    with (local / name).open("ab") as out:
        out.write(b" ")
    with pytest.raises(ProfitTaxRuleError, match="цілісність"):
        export(build_report(_view(asset=True)))
    (local / name).unlink()
    with pytest.raises(ProfitTaxRuleError, match="недоступна"):
        export(build_report(_view(asset=True)))


def test_xsd_rejects_bad_document_even_when_well_formed():
    schema = xml._SCHEMAS / "J0100129.xsd"
    with pytest.raises(ProfitTaxRuleError, match="XSD"):
        xml._validate(schema, b"<DECLAR><DECLARBODY/></DECLAR>")


def test_validator_missing_or_timeout_never_emits_an_unchecked_package(monkeypatch):
    report = build_report(_view())
    with monkeypatch.context() as context:
        context.setattr(shutil, "which", lambda _: None)
        with pytest.raises(ProfitTaxRuleError, match="xmllint"):
            export(report)

    def timeout(argv, **kwargs):
        assert "--nonet" in argv and argv[-1] == "-"
        assert Path(argv[-2]).parent != xml._SCHEMAS
        raise subprocess.TimeoutExpired(argv, kwargs["timeout"])

    monkeypatch.setattr(subprocess, "run", timeout)
    with pytest.raises(ProfitTaxRuleError, match="недоступна"):
        export(report)


@pytest.mark.parametrize("reference", ["Рішення № 5", "15.01.2026", "№ від 03.01.2026",
                                        "№ 22 від 31.02.2026", "Наказ № 5 від 16.01.2027"])
def test_incomplete_waiver_retained_in_draft_but_not_exported(reference, monkeypatch):
    monkeypatch.setattr(xml, "_today", lambda: date(2027, 1, 15))
    view = _view(waiver=True)
    view["payload"]["input"]["waiver_source"] = reference
    view["digest"] = fingerprint(view["payload"])
    report = build_report(view)
    with pytest.raises(ProfitTaxRuleError, match="наказу"):
        export(report, waiver=reference, financials="small", filled_on="2027-01-15")


def test_earlier_document_is_not_redated_when_used_in_the_next_year():
    source = "Наказ від 10.02.2025 № 5/А"
    assert xml._decision(source, date(2027, 1, 15)) == source

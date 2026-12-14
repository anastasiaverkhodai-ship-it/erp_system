"""Unsigned XML copies only. Never accept incoming XML or call DPS."""
from datetime import date, datetime
from hashlib import sha256
from io import BytesIO
import json
from pathlib import Path
import re
import shutil
import subprocess
from tempfile import TemporaryDirectory
from xml.etree import ElementTree as ET
from zipfile import ZIP_DEFLATED, ZipFile, ZipInfo
from zoneinfo import ZoneInfo

from app.schemas.profit_tax_xml import XmlExport
from app.services.profit_tax_rules import ProfitTaxRuleError, YEAR_END
from app.services.profit_tax_xml_fields import map_fields


_SCHEMAS = Path(__file__).resolve().parents[1] / "data/profit_tax_forms/2026"
_MANIFEST = "f00a61782e6227cf7d0a663f25244851b2a38a058bf2be7b59ca0e91859f748b"
_FORMS = {"main": "001", "ri": "118", "am": "106"}
_STATUS = {"regular": ("1", "HZ"), "replacement": ("2", "HZN"), "correction": ("3", "HZU")}
_PERIOD = {
    3: ("2", "H1KV", date(2026, 5, 11)),
    6: ("3", "HHY", date(2026, 8, 10)),
    9: ("4", "H3KV", date(2026, 11, 9)),
    12: ("5", "HY", date(2027, 3, 1)),
}
_FINANCIALS = {"interim": (1, 2), "full": (1, 2, 3, 4, 5), "small": (6, 7), "micro": (8, 9)}
_BROKEN = "Не вдалося перевірити цілісність схем ДПС. Пакет не створено."


def _today():
    return datetime.now(ZoneInfo("Europe/Kyiv")).date()


def _edition(end, data):
    # Reproduce historical copies as at D_FILL. No entitlement to file today.
    day = data.filled_on
    if not end < day <= min(_today(), _PERIOD[12][2]):
        raise ProfitTaxRuleError("Перевірте дату заповнення і закінчення звітного періоду.")
    deadline = _PERIOD[end.month][2]
    if ((data.status == "replacement" and day > deadline)
            or (data.status == "correction" and day <= deadline)):
        raise ProfitTaxRuleError("Тип виправлення не відповідає граничному строку за цей період.")
    if (end == YEAR_END and data.financials == "interim"
            or end != YEAR_END and data.financials == "full"):
        raise ProfitTaxRuleError("Перевірте комплект фінансової звітності за обраний період.")
    return "29" if day < date(2026, 10, 1) else "30"


def _decision(reference, filled_on):
    """Check the order reference only on export, leaving existing snapshots readable."""
    message = "Вкажіть у рішенні номер і дату наказу, наприклад № 7-О від 15.01.2026."
    number = r"№ *(?P<number>[^№]+?)"
    day = r"(?P<day>[0-9]{2}\.[0-9]{2}\.[0-9]{4})"
    prefix = r"(?:(?:Наказ|Рішення) )?"
    match = re.fullmatch(prefix + number + " від " + day, reference, re.I)
    if not match:
        match = re.fullmatch(prefix + "(?:від )?" + day + " " + number, reference, re.I)
    if not match or not any(c.isalnum() for c in match["number"]):
        raise ProfitTaxRuleError(message)
    try:
        issued = datetime.strptime(match["day"], "%d.%m.%Y").date()
    except ValueError:
        raise ProfitTaxRuleError(message) from None
    if issued > filled_on:
        raise ProfitTaxRuleError("Дата наказу пізніша за дату декларації.")
    return reference


def _main_fields(report, data, frequency, waiver, accepted, marker):
    main = dict(HNAME=report["company_name"], HKVED=data.kved, HLOC=data.address,
                HZIP=data.zip_code, HSTI=data.authority_name, HKBOS=data.director_tax_id,
                HFILL=data.filled_on.strftime("%d%m%Y"), HD11="1")
    main[{"annual": "H02", "quarterly": "H01"}[frequency]] = "1"
    main.update({f"HF{i}": "1" for i in _FINANCIALS[data.financials]})
    if data.accountant:
        main["HKBUH"] = data.accountant_tax_id
    if waiver:
        main.update(HJ2="1", T2RXXXXG2S=_decision(waiver, data.filled_on))
    if data.status != "regular":
        from app.services.profit_tax_report import verify_snapshot

        if not accepted or accepted["id"] != data.accepted_draft_id or accepted["revision"] >= report["revision"]:
            raise ProfitTaxRuleError("Оберіть попередній прийнятий розрахунок за цей період.")
        old = verify_snapshot(accepted)
        if any(old[key] != report[key] for key in ("company_id", "period_start", "period_end", "profile_id")):
            raise ProfitTaxRuleError("База виправлення належить іншому платнику, профілю або періоду.")
        if data.status == "correction":
            delta = int(report["indicators"]["19"]) - int(old["indicators"]["19"])
            if delta > 0 and not data.relief_confirmed:
                raise ProfitTaxRuleError("Для збільшення перевірте застосовність пп. 69.38 ПКУ. Штраф і пеню ERP не розраховує.")
            main.update(HZYP="2026", R029G3=str(delta))
            main[marker + "P"] = "1"
    return main


def _copy_schemas(folder, codes):
    manifest = (_SCHEMAS / "manifest.json").read_bytes()
    if sha256(manifest).hexdigest() != _MANIFEST:
        raise ProfitTaxRuleError(_BROKEN)
    entries = json.loads(manifest)["files"]
    for file in ("common_types.xsd", *(code + ".xsd" for code in codes)):
        content = (_SCHEMAS / file).read_bytes()
        if sha256(content).hexdigest() != entries[file]["sha256"]:
            raise ProfitTaxRuleError(_BROKEN)
        (folder / file).write_bytes(content)


def _add(parent, fields):
    for tag, value in fields.items():
        ET.SubElement(parent, tag).text = value


def _document(schema, section, data, end, codes, names, fields):
    status = _STATUS[data.status][0]
    root = ET.Element("DECLAR", {"xmlns:xsi": "http://www.w3.org/2001/XMLSchema-instance",
                                 "xsi:noNamespaceSchemaLocation": schema.name})
    head = ET.SubElement(root, "DECLARHEAD")
    authority = data.authority_code

    def identity(key):
        return dict(C_DOC="J01", C_DOC_SUB=_FORMS[key], C_DOC_VER=codes[key][-2:],
                    C_DOC_TYPE=str(data.sequence), C_DOC_CNT=str(data.number))

    _add(head, dict(TIN=data.edrpou, **identity(section), C_REG=str(int(authority[:2])),
                    C_RAJ=str(int(authority[2:])), PERIOD_MONTH=str(end.month),
                    PERIOD_TYPE=_PERIOD[end.month][0], PERIOD_YEAR=str(end.year),
                    C_STI_ORIG=str(int(authority)), C_DOC_STAN=status))
    if len(codes) > 1:
        links = ET.SubElement(head, "LINKED_DOCS")
        targets = [key for key in codes if key != "main"] if section == "main" else ["main"]
        for index, key in enumerate(targets, 1):
            link = ET.SubElement(links, "DOC", NUM=str(index), TYPE="2" if key == "main" else "1")
            _add(link, dict(**identity(key), C_DOC_STAN=status, FILENAME=names[key]))
    _add(head, dict(D_FILL=data.filled_on.strftime("%d%m%Y"), SOFTWARE="ERP"))
    body = ET.SubElement(root, "DECLARBODY")
    # Only use the pinned schema for ordering. Never discard unknown fields.
    template = ET.fromstring(schema.read_text(encoding="cp1251"))
    order = template.findall("./{*}complexType[@name='DBody']//{*}element")
    remaining = fields.copy()
    for element in order:
        key = element.get("name")
        if key in remaining:
            attributes = {"ROWNUM": "1"} if key == "T2RXXXXG2S" else {}
            ET.SubElement(body, key, attributes).text = remaining.pop(key)
    if remaining:
        raise ProfitTaxRuleError(_BROKEN)
    xml = ET.tostring(root, encoding="unicode", short_empty_elements=False)
    return b'<?xml version="1.0" encoding="windows-1251"?>' + xml.encode("cp1251")


def _validate(schema, xml):
    binary = shutil.which("xmllint")
    if not binary:
        raise ProfitTaxRuleError("Для перевірки XML серверу потрібна утиліта xmllint.")
    # No user-controlled path, DTD, catalog, network access or file containing taxpayer data.
    result = subprocess.run([binary, "--nonet", "--noout", "--schema", str(schema), "-"],
                            input=xml, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                            timeout=10, env={"XML_CATALOG_FILES": ""})
    if result.returncode:
        raise ProfitTaxRuleError(f"Документ {schema.stem} не пройшов перевірку XSD. Перевірте реквізити й суми.")


def build_package(report, data: XmlExport, *, edrpou, frequency, waiver, accepted=None):
    if not data.confirmed or data.edrpou != edrpou or report["report_digest"] != data.report_digest:
        raise ProfitTaxRuleError("Перевірте ЄДРПОУ, актуальність звіту й підтвердження реквізитів.")
    mapped = map_fields(report)
    end = date.fromisoformat(report["period_end"])
    version = _edition(end, data)
    period, marker, _ = _PERIOD[end.month]
    status, state = _STATUS[data.status]
    shared = {state: "1", marker: "1", "HTIN": edrpou, "HZY": str(end.year), "HBOS": data.director}
    if data.accountant:
        shared["HBUH"] = data.accountant
    mapped["main"].update(_main_fields(report, data, frequency, waiver, accepted, marker))
    codes = {key: "J01" + sub + version for key, sub in _FORMS.items() if mapped[key] is not None}
    names = {key: (f"{data.authority_code}{edrpou:0>10}{code}{status}{data.sequence:02}{data.number:07}"
                   f"{period}{end.month:02}{end.year}{data.authority_code}.xml") for key, code in codes.items()}
    result = BytesIO()
    try:
        with TemporaryDirectory() as temp, ZipFile(result, "w") as archive:
            folder = Path(temp)
            _copy_schemas(folder, codes.values())
            for key, code in codes.items():
                schema = folder / (code + ".xsd")
                xml = _document(schema, key, data, end, codes, names, shared | mapped[key])
                _validate(schema, xml)
                archive.writestr(ZipInfo(names[key]), xml, compress_type=ZIP_DEFLATED)
    except UnicodeEncodeError:
        raise ProfitTaxRuleError("Реквізити містять символи поза кодуванням Windows-1251.") from None
    except (OSError, subprocess.SubprocessError, ET.ParseError):
        raise ProfitTaxRuleError("Перевірка XML недоступна. Пакет не створено.") from None
    return result.getvalue(), version

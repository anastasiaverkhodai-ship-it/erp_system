"""Read-only comparison of retained XML with a separately supplied register extract.

A match describes the supplied records only. It never authenticates an issuer,
records a mapping decision, grants signing rights or authorizes filing.
"""
from datetime import date
from hashlib import sha256
import json
from typing import Annotated, Literal
from xml.etree import ElementTree as ET

from pydantic import Field, model_validator
from sqlalchemy import select

from app.models.payroll_regulatory_artifact import PayrollRegulatoryArtifact
from app.schemas.payroll_annex_archive import Code, Digest, Evidence, Positive, StrictInput
from app.services.payroll_annex_retention import ArchiveMissing, load_verified
from app.services.payroll_regulatory_artifact_service import read_regulatory_artifact


Text = Annotated[str, Field(min_length=1, max_length=500)]
Kind = Literal["d1", "4df", "d5", "d6"]
CompanyNumber = Annotated[str, Field(pattern=r"^[0-9]{8}$")]


class HeaderCheck(StrictInput):
    trusted_sha256: Digest
    extract: Evidence
    documents: list[Evidence] = Field(min_length=1, max_length=16)


class Mandate(StrictInput):
    role: Literal["director", "accountant"]
    company_tax_number: CompanyNumber
    identity: Text
    name: Text
    forms: list[Kind] = Field(min_length=1, max_length=4)
    valid_from: str
    valid_through: str | None
    revoked_from: str | None
    checked_through: str
    document_sha256: Digest


class HeaderRegister(StrictInput):
    version: Literal["erp.annex.header.v1"]
    company_id: Positive
    report_id: Positive
    kind: Kind
    document_type: Literal["original", "new", "correction"]
    reporting_month: str = Field(pattern=r"^[0-9]{4}-(0[1-9]|1[0-2])$")
    filing_date: str
    company_name: Text
    company_tax_number: CompanyNumber
    tax_office_code: Code
    document_number: Positive
    header_documents: list[Digest] = Field(min_length=1, max_length=16)
    director: Mandate
    accountant: Mandate | None
    director_only: bool
    predecessor_tax_number: CompanyNumber | None = None
    agreement_number: Text | None = None
    agreement_date: str | None = None
    branch_code: Text | None = None
    report_number: Positive | None = None
    territorial_code: Text | None = None
    employment_count: int | None = Field(default=None, ge=0)
    civil_contract_count: int | None = Field(default=None, ge=0)

    @model_validator(mode="after")
    def check_form(self):
        if self.director_only != (self.accountant is None):
            raise ValueError("Inconsistent signing arrangement")
        if (self.agreement_number is None) != (self.agreement_date is None):
            raise ValueError("Incomplete agreement")
        for value in (self.report_number, self.territorial_code, self.employment_count,
                      self.civil_contract_count):
            if (value is not None) != (self.kind == "4df"):
                raise ValueError("Wrong 4DF fields")
        if self.kind not in ("d1", "d5") and (self.agreement_date or self.branch_code):
            raise ValueError("Unsupported agreement or branch")
        if self.predecessor_tax_number and (self.kind == "4df" or self.document_type != "correction"):
            raise ValueError("Unexpected predecessor")
        return self


def _unique(items):
    result = dict(items)
    if len(result) != len(items):
        raise ValueError("Duplicate register key")
    return result


def _day(raw):
    value = date.fromisoformat(raw)
    if value.isoformat() != raw:
        raise ValueError("Noncanonical register date")
    return value


def _check_mandate(register, mandate, role, day):
    if (mandate.role != role or mandate.company_tax_number != register.company_tax_number
            or register.kind not in mandate.forms or len(set(mandate.forms)) != len(mandate.forms)
            or not _day(mandate.valid_from) <= day <= _day(mandate.checked_through)
            or (mandate.valid_through is not None and _day(mandate.valid_through) < day)
            or (mandate.revoked_from is not None and _day(mandate.revoked_from) <= day)):
        raise ValueError("Mandate does not cover this document")


def _records(data):
    extract = data.extract.decode()
    try:
        raw = json.loads(extract["content"].decode("utf-8"), object_pairs_hook=_unique)
    except RecursionError:
        raise ValueError("Nested register") from None
    record = HeaderRegister.model_validate(raw)
    day = _day(record.filing_date)
    needed = set(record.header_documents)
    if len(needed) != len(record.header_documents):
        raise ValueError("Duplicate header source")
    for role in ("director", "accountant"):
        mandate = getattr(record, role)
        if mandate is not None:
            _check_mandate(record, mandate, role, day)
            needed.add(mandate.document_sha256)
    if (any(not item.reference.strip() for item in [data.extract, *data.documents])
            or len(needed) != len(data.documents) or data.extract.sha256 in needed
            or {item.decode()["sha256"] for item in data.documents} != needed):
        raise ValueError("Supporting files do not match register")
    return record


def _verify_cells(section, expected):
    for tag, value in expected.items():
        matches = section.findall(tag)
        if value is None:
            if matches:
                raise ValueError("Unexpected header field")
        elif (len(matches) != 1 or matches[0].text != str(value)
                or matches[0].attrib or len(matches[0])):
            raise ValueError("Header does not match register")


def _compare_xml(xml, record):
    root = ET.fromstring(xml)
    year, month = record.reporting_month.split("-")
    day = _day(record.filing_date).strftime("%d%m%Y")
    flag, status = {"original": ("HZ", 1), "new": ("HZN", 2),
                    "correction": ("HZU", 3)}[record.document_type]
    office = record.tax_office_code
    _verify_cells(root.find("DECLARHEAD"), dict(
        TIN=record.company_tax_number, D_FILL=day, C_STI_ORIG=office,
        C_REG=int(office[:2]), C_RAJ=int(office[2:]), C_DOC_CNT=record.document_number,
        C_DOC_STAN=status, PERIOD_YEAR=year, PERIOD_MONTH=int(month)))
    accountant = record.accountant
    body = dict(HZ=None, HZN=None, HZU=None, HZY=year, HZM=int(month),
                HTIN=record.company_tax_number, HNAME=record.company_name, HFILL=day,
                HKBOS=record.director.identity, HBOS=record.director.name,
                HKBUH=accountant.identity if accountant else None,
                HBUH=accountant.name if accountant else None,
                HTIN1=record.predecessor_tax_number, HFIL=record.branch_code,
                HDDGV=_day(record.agreement_date).strftime("%d%m%Y") if record.agreement_date else None,
                HNDGV=record.agreement_number, HNUM=record.report_number,
                HKATOTTG=record.territorial_code, R00G01I=record.employment_count,
                R00G02I=record.civil_contract_count)
    body[flag] = 1
    _verify_cells(root.find("DECLARBODY"), body)


async def compare_header(db, *, company_id, report_id, data: HeaderCheck):
    record = _records(data)
    if (company_id, report_id) != (record.company_id, record.report_id):
        raise ValueError("Wrong scope")
    with db.no_autoflush:
        if record.kind == "4df":
            identifier = await db.scalar(select(PayrollRegulatoryArtifact.id).filter_by(
                company_id=company_id, report_id=report_id))
            if identifier is None:
                raise ArchiveMissing()
            row = await read_regulatory_artifact(db, company_id=company_id, artifact_id=identifier)
            xml, digest = bytes(row.xml_bytes), row.artifact_sha256
            scope = (row.report_kind, row.document_type, row.source_snapshot["reporting_month"])
        else:
            row, packet, xml = await load_verified(db, company_id=company_id, report_id=report_id)
            digest = row.archive_sha256
            draft = packet["preview"]["draft_scope"]
            scope = (draft["kind"], packet["document_type"], draft["reporting_month"])
    if (data.trusted_sha256 != digest or sha256(xml).hexdigest() != row.xml_sha256
            or scope != (record.kind, record.document_type, record.reporting_month)):
        raise ValueError("Wrong retained document")
    _compare_xml(xml, record)
    result = dict(status="HEADER_SOURCE_MATCH", company_id=company_id, report_id=report_id,
                  kind=record.kind, document_type=record.document_type, reporting_month=record.reporting_month,
                  filing_date=record.filing_date, trusted_sha256=digest, xml_sha256=row.xml_sha256,
                  extract_sha256=data.extract.sha256, documents_sha256=sorted(e.sha256 for e in data.documents),
                  official_generation="BLOCKED", statutory_mapping_approved=False,
                  issuer_authenticated=False, signatory_authority_verified=False, regulator_accepted=False)
    return dict(result, comparison_sha256=sha256(json.dumps(
        result, sort_keys=True, separators=(",", ":")).encode()).hexdigest())

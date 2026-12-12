"""Reviewed other-employer wage documents, scoped to one employee and case."""
from datetime import date
from decimal import Decimal
from typing import Literal
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator, model_serializer
from app.schemas.payroll_sick_care_evidence import CareDocument


class ExternalInsuranceMonth(BaseModel):
    model_config=ConfigDict(extra='forbid')
    month: date
    covered_through: date | None = None
    contribution_bearing_earnings: Decimal = Field(ge=0,max_digits=18,decimal_places=2)

    @model_serializer(mode='wrap')
    def preserve_existing_month_payload(self, handler):
        result=handler(self)
        if self.covered_through is None:
            result.pop('covered_through',None)
        return result

    @model_validator(mode='after')
    def month_start(self):
        if self.month.day != 1:
            raise ValueError('Other-employer earnings must identify a calendar month')
        if self.covered_through is not None and self.covered_through.replace(day=1)!=self.month:
            raise ValueError('Partial wage evidence must end in its stated month')
        return self


class ExternalCaseMonthFact(BaseModel):
    """Source-only information in an archived other-employer document.

    An amount has the meaning stated by the issuer. It cannot replace a
    missing calculation, medical certificate or historical contribution base.
    """
    model_config = ConfigDict(extra='forbid', str_strip_whitespace=True)
    employer_identifier: str = Field(min_length=1, max_length=30)
    contract_reference: str = Field(min_length=1, max_length=200)
    insured_tax_number: str = Field(pattern=r'^[0-9]{10}$')
    medical_case_reference: str = Field(min_length=1, max_length=200)
    month: date
    amount_kind: Literal['accrued_salary', 'contractual_salary', 'unclassified']
    amount: Decimal = Field(ge=0, max_digits=18, decimal_places=2)
    currency: Literal['UAH']
    as_of: date
    document: CareDocument
    received_on: date
    archive_reference: str = Field(min_length=1, max_length=500)
    verification_reference: str = Field(min_length=1, max_length=500)

    @field_validator('amount', mode='before')
    @classmethod
    def exact_amount(cls, value):
        if isinstance(value, (bool, float)):
            raise ValueError('Use an exact decimal string or integer for case-month earnings')
        return value

    @model_validator(mode='after')
    def dated_document(self):
        if self.as_of.replace(day=1) != self.month or not self.as_of <= self.document.issued_on <= self.received_on:
            raise ValueError('Case-month fact requires the stated month and dated document receipt')
        if self.amount_kind == 'contractual_salary' and self.amount <= 0:
            raise ValueError('A documented contractual salary must be positive')
        return self


class ExternalEmployerCertificate(BaseModel):
    model_config=ConfigDict(extra='forbid',str_strip_whitespace=True)
    employer_identifier: str = Field(min_length=1,max_length=30)
    employment_kind: Literal['primary','secondary']
    insured_tax_number: str = Field(pattern=r'^[0-9]{10}$')
    source_kind: Literal['employer_certificate','pfu_individual_registry']
    document: CareDocument
    case_average_daily: Decimal | None = Field(default=None,ge=0,max_digits=18,decimal_places=4)
    case_average_document: CareDocument | None = None
    employed_from: date
    employed_until: date | None = None
    months: list[ExternalInsuranceMonth] = Field(max_length=12)
    case_month: ExternalCaseMonthFact | None = None

    @model_serializer(mode='wrap')
    def preserve_prior_certificate(self, handler):
        value = handler(self)
        if self.case_month is None:
            value.pop('case_month', None)
        return value

    @model_validator(mode='after')
    def validate_months(self):
        if self.employed_until is not None and self.employed_until < self.employed_from:
            raise ValueError('Invalid other-employer employment interval')
        if (self.case_average_daily is None) != (self.case_average_document is None):
            raise ValueError('Other-job case average requires its supporting calculation document')
        months=[row.month for row in self.months]
        if len(months)!=len(set(months)):
            raise ValueError('Duplicate month in other-employer certificate')
        if self.employment_kind=='secondary' and self.source_kind!='employer_certificate':
            raise ValueError('Additional secondary employers require their wage certificates')
        fact = self.case_month
        if not self.months and (fact is None or fact.amount_kind != 'contractual_salary'
                or self.case_average_document is None or self.source_kind != 'employer_certificate'):
            raise ValueError('Empty history requires a documented first-day job and separate case average')
        if fact is not None:
            if (fact.employer_identifier != self.employer_identifier or fact.insured_tax_number != self.insured_tax_number
                    or fact.document.issuer != self.document.issuer or fact.as_of < self.employed_from
                    or (self.employed_until is not None and fact.as_of > self.employed_until)):
                raise ValueError('Case-month fact must identify the same employer, employment and insured person')
            if self.source_kind == 'pfu_individual_registry' and fact.amount_kind != 'accrued_salary':
                raise ValueError('Registry data can only document accrued earnings')
        return self


class ExternalInsuranceEvidence(BaseModel):
    model_config=ConfigDict(extra='forbid',str_strip_whitespace=True)
    employment_contract_id: int = Field(gt=0)
    insured_tax_number: str = Field(pattern=r'^[0-9]{10}$')
    case_start: date
    medical_case_reference: str = Field(min_length=1,max_length=200)
    certificate_kind: Literal['electronic','certified_paper_copy']
    medical_certificate: CareDocument
    primary_employer_certification: CareDocument | None = None
    employer_roster_document: CareDocument
    declared_other_employer_identifiers: list[str] = Field(min_length=1,max_length=30)
    certificates: list[ExternalEmployerCertificate] = Field(min_length=1,max_length=30)

    @model_validator(mode='after')
    def complete_roster(self):
        ids=[c.employer_identifier for c in self.certificates]
        declared=self.declared_other_employer_identifiers
        if len(ids)!=len(set(ids)) or len(declared)!=len(set(declared)) or set(ids)!=set(declared):
            raise ValueError('Every declared other employer requires exactly one certificate')
        if sum(c.employment_kind=='primary' for c in self.certificates)!=1:
            raise ValueError('Exactly one primary employer is required')
        for certificate in self.certificates:
            fact = certificate.case_month
            if fact is not None and (fact.month != self.case_start.replace(day=1)
                    or fact.medical_case_reference != self.medical_case_reference
                    or fact.document.issued_on < self.case_start
                    or (fact.amount_kind == 'contractual_salary' and fact.as_of != self.case_start)):
                raise ValueError('Case-month salary proof must identify the actual medical case and date')
            if not certificate.months and certificate.employed_from != self.case_start:
                raise ValueError('Missing prior months are not zero earnings or evidence of first-day employment')
            if any(month.month > self.case_start.replace(day=1) or (month.month == self.case_start.replace(day=1) and (month.covered_through is None or month.covered_through >= self.case_start)) for month in certificate.months):
                raise ValueError('Other-employer earnings must be documented before the case, including any partial current month')
            if certificate.insured_tax_number != self.insured_tax_number:
                raise ValueError('Other-employer certificate belongs to another insured person')
            if certificate.employed_from>self.case_start or (certificate.employed_until and certificate.employed_until<self.case_start):
                raise ValueError('Other-employer employment must apply on the insurance case date')
            if certificate.source_kind=='pfu_individual_registry' and self.case_start<date(2026,5,1):
                raise ValueError('Registry alternative requires the rule effective 2026-05-01')
        if self.certificate_kind=='certified_paper_copy' and not self.primary_employer_certification:
            raise ValueError('Paper copy requires primary-employer certification')
        return self

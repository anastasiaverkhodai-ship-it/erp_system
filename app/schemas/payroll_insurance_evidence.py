from datetime import date, datetime
from decimal import Decimal
from typing import Literal
from pydantic import BaseModel, ConfigDict, Field, model_validator
from app.schemas.payroll_sick_care_evidence import SickChildCareEvidence
from app.schemas.payroll_external_insurance_evidence import ExternalInsuranceEvidence
from app.schemas.payroll_short_insurance_earnings import ShortInsuranceEarnings
from app.schemas.payroll_excluded_insurance_reference import ExcludedInsuranceReference
from app.schemas.payroll_minimum_insurance_salary import MinimumInsuranceSalary


from app.schemas.payroll_insurance_reference_absences import InsuranceReferenceAbsences


class InsuranceEvidenceCreate(BaseModel):
    model_config = ConfigDict(extra='forbid', str_strip_whitespace=True)
    employee_id: int = Field(gt=0)
    case_start: date
    total_service_months: int = Field(ge=0, strict=True)
    service_days: int = Field(default=0, ge=0, le=29, strict=True)
    recent_service_months: Decimal = Field(ge=0, le=12, max_digits=6, decimal_places=3)
    entitlement: Literal['standard','chornobyl_1_3','veteran','rehabilitated','maidan_victim','fallen_veteran_defender_family','nazi_persecution_victim','eligible_blood_donor'] = 'standard'
    entitlement_reference: str | None = Field(default=None, min_length=1, max_length=500)
    document_reference: str = Field(min_length=1, max_length=500)
    issued_on: date
    request_key: str = Field(min_length=1, max_length=200)
    child_care: SickChildCareEvidence | None = None
    external_employment: ExternalInsuranceEvidence | None = None
    short_earnings: ShortInsuranceEarnings | None = None
    excluded_reference: ExcludedInsuranceReference | None = None
    minimum_salary: MinimumInsuranceSalary | None = None
    reference_absences: InsuranceReferenceAbsences | None = None

    @model_validator(mode='after')
    def validate_service(self):
        if self.recent_service_months > self.total_service_months + Decimal(self.service_days)/30:
            raise ValueError('Recent insurance service cannot exceed total service')
        if self.entitlement != 'standard' and not self.entitlement_reference:
            raise ValueError('A full-rate entitlement requires supporting evidence')
        if self.child_care:
            if self.case_start != self.child_care.care_start:
                raise ValueError('Child-care evidence must identify the same case start')
            for name in type(self.child_care).model_fields:
                document = getattr(self.child_care, name)
                if hasattr(document, 'issued_on') and document.issued_on > self.issued_on:
                    raise ValueError('Supporting document was issued after this evidence packet')
        if self.external_employment:
            packet=self.external_employment
            if packet.case_start != self.case_start:
                raise ValueError('External employment evidence must identify the same case')
            documents=[packet.medical_certificate,packet.employer_roster_document,
                       packet.primary_employer_certification,*[c.document for c in packet.certificates],
                       *[c.case_average_document for c in packet.certificates]]
            if any(document and document.issued_on>self.issued_on for document in documents):
                raise ValueError('Other-employer document was issued after the evidence packet')
            if any(c.case_month and c.case_month.received_on > self.issued_on for c in packet.certificates):
                raise ValueError('Other-employer case-month evidence was received after the packet')
            if self.child_care and packet.medical_case_reference!=self.child_care.medical_case_reference:
                raise ValueError('Care and external employment must identify the same medical case')
        if self.short_earnings:
            if self.short_earnings.periods[-1].end >= self.case_start:
                raise ValueError('Actual earnings must precede the insurance case')
            if any(item.document.issued_on > self.issued_on for item in [*self.short_earnings.periods,*self.short_earnings.exclusions]):
                raise ValueError('Short earnings document was issued after the evidence packet')
        if self.excluded_reference:
            if self.short_earnings or self.excluded_reference.end >= self.case_start:
                raise ValueError('Choose a single applicable earnings reference period')
            if any(item.document.issued_on > self.issued_on for item in self.excluded_reference.exclusions):
                raise ValueError('Absence confirmation was issued after the evidence packet')
        if self.reference_absences:
            if self.short_earnings or self.excluded_reference or self.reference_absences.end>=self.case_start:
                raise ValueError('Reference classifications require a single applicable completed reference')
            if any(item.document.issued_on>self.issued_on for item in self.reference_absences.exclusions):
                raise ValueError('Reference absence document postdates its evidence packet')
        if self.minimum_salary:
            if any(doc.issued_on>self.issued_on for doc in (self.minimum_salary.salary_policy_document,self.minimum_salary.work_fraction_document)):
                raise ValueError('Salary-policy proof was issued after the evidence packet')
        return self


class InsuranceEvidenceReview(BaseModel):
    model_config = ConfigDict(extra='forbid')
    approved: bool


class InsuranceEvidenceRead(InsuranceEvidenceCreate):
    model_config = ConfigDict(from_attributes=True)
    id: int
    company_id: int
    status: str
    created_by: int
    created_at: datetime
    reviewed_by: int | None
    reviewed_at: datetime | None


class SickHistoryCalculationCreate(BaseModel):
    model_config = ConfigDict(extra='forbid')
    insurance_evidence_id: int = Field(gt=0)

"""Documented employee-month tax-policy correction requests."""
from datetime import date
from pydantic import BaseModel, ConfigDict, Field, model_validator
from app.schemas.payroll_tax_policy import TaxProfileCreate, TaxBaseRuleCreate


class TaxProfileCorrection(TaxProfileCreate):
    supersedes_id: int | None = Field(default=None, gt=0)
    effective_to: date


class TaxBaseRuleCorrection(TaxBaseRuleCreate):
    supersedes_id: int | None = Field(default=None, gt=0)
    effective_to: date


class TaxPolicyCorrectionChanges(BaseModel):
    model_config = ConfigDict(extra='forbid')
    profiles: list[TaxProfileCorrection] = Field(default_factory=list)
    rules: list[TaxBaseRuleCorrection] = Field(default_factory=list)

    @model_validator(mode='after')
    def nonempty(self):
        if not self.profiles and not self.rules:
            raise ValueError('At least one documented tax-policy change is required')
        return self


class TaxPolicyCorrectionCreate(BaseModel):
    model_config = ConfigDict(extra='forbid', str_strip_whitespace=True)
    calculation_id: int = Field(gt=0)
    request_key: str = Field(min_length=1, max_length=100)
    reason: str = Field(min_length=10, max_length=2000)
    correction_date: date
    evidence_reference: str = Field(min_length=8, max_length=1000)
    evidence_date: date
    changes: TaxPolicyCorrectionChanges

    @model_validator(mode='after')
    def evidence_dates(self):
        if self.evidence_date > self.correction_date:
            raise ValueError('Evidence date cannot follow the correction date')
        return self

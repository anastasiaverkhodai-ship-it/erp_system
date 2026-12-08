"""Documented employee-month tax-policy correction requests."""
from __future__ import annotations
from datetime import date
from pydantic import BaseModel, ConfigDict, Field, model_validator, model_serializer
from app.schemas.payroll_tax_policy import TaxProfileCreate, TaxBaseRuleCreate
from app.schemas.payroll_psp_recalculation import PSPRecalculationBasis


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
    changes: TaxPolicyCorrectionChanges | PSPRecalculationChanges
    recalculation_basis: PSPRecalculationBasis | None = None

    @model_serializer(mode='wrap')
    def stable_old_payload(self, handler):
        result = handler(self)
        if self.recalculation_basis is None:
            result.pop('recalculation_basis', None)
        return result

    @model_validator(mode='after')
    def evidence_dates(self):
        if self.evidence_date > self.correction_date:
            raise ValueError('Evidence date cannot follow the correction date')
        empty = not self.changes.profiles and not self.changes.rules
        if empty != (self.recalculation_basis is not None):
            raise ValueError('Empty changes require an exclusive documented PSP recalculation basis')
        if self.recalculation_basis:
            command = self.recalculation_basis.command
            if (self.reason != command.reason or self.correction_date != command.correction_date
                    or self.evidence_date != self.recalculation_basis.trigger_date):
                raise ValueError('Recalculation command and monthly correction fields differ')
        return self


class PSPRecalculationChanges(BaseModel):
    model_config = ConfigDict(extra='forbid')
    profiles: list[TaxProfileCorrection] = Field(default_factory=list, max_length=0)
    rules: list[TaxBaseRuleCorrection] = Field(default_factory=list, max_length=0)


TaxPolicyCorrectionCreate.model_rebuild()

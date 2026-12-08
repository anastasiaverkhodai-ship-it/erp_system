"""Typed command and server-built proof for mandatory employee-year PSP review."""
from datetime import date
from typing import Annotated, Literal
from pydantic import BaseModel, ConfigDict, Field, model_validator

ID = Annotated[int, Field(gt=0, strict=True)]
SHA = Annotated[str, Field(pattern=r'^[0-9a-f]{64}$')]


class Strict(BaseModel):
    model_config = ConfigDict(extra='forbid', str_strip_whitespace=True)


class PSPRecalculationTrigger(Strict):
    kind: Literal['annual', 'employer_change', 'termination', 'claim_revision']
    tax_year: int = Field(ge=2026, le=2026, strict=True)
    through_month: date
    payroll_period_ids: list[ID] = Field(min_length=1, max_length=12)
    claim_id: ID | None = None
    employment_contract_id: ID | None = None

    @model_validator(mode='after')
    def scope(self):
        if self.through_month.day != 1 or self.through_month.year != self.tax_year:
            raise ValueError('Recalculation must identify a calendar month in its supported tax year')
        if self.payroll_period_ids != sorted(set(self.payroll_period_ids)):
            raise ValueError('Payroll periods must be distinct and sorted')
        if self.kind == 'annual' and self.through_month.month != 12:
            raise ValueError('Annual recalculation includes the final month of the year')
        if (self.kind in {'employer_change', 'claim_revision'}) != (self.claim_id is not None):
            raise ValueError('Claim trigger must identify its latest approved native claim')
        if (self.kind == 'termination') != (self.employment_contract_id is not None):
            raise ValueError('Termination trigger must identify its native ended contract')
        return self


class PSPRecalculationCreate(Strict):
    employee_id: ID
    request_key: str = Field(min_length=1, max_length=65)
    reason: str = Field(min_length=10, max_length=2000)
    correction_date: date
    trigger: PSPRecalculationTrigger


class PSPRecalculationMember(Strict):
    payroll_period_id: ID
    calculation_ids: list[ID] = Field(min_length=1)
    source_sha256: SHA

    @model_validator(mode='after')
    def distinct(self):
        if self.calculation_ids != sorted(set(self.calculation_ids)):
            raise ValueError('Every current employee-month calculation must occur once')
        return self


class PSPRecalculationBasis(Strict):
    version: Literal['psp-recalculation-basis-v1'] = 'psp-recalculation-basis-v1'
    command: PSPRecalculationCreate
    trigger_date: date
    members: list[PSPRecalculationMember] = Field(min_length=1, max_length=12)

    @model_validator(mode='after')
    def membership(self):
        identifiers = [member.payroll_period_id for member in self.members]
        if identifiers != self.command.trigger.payroll_period_ids:
            raise ValueError('Reviewed batch must include exactly the complete requested period set')
        if self.trigger_date > self.command.correction_date:
            raise ValueError('Trigger cannot follow its correction')
        return self

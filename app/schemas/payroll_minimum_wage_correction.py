from datetime import date
from pydantic import BaseModel, ConfigDict, Field, model_validator
from app.schemas.payroll_calculation import PayrollMinimumWageContext


class MinimumWageMonthCorrectionCreate(BaseModel):
    model_config = ConfigDict(extra='forbid', str_strip_whitespace=True)
    calculation_id: int = Field(gt=0, strict=True)
    request_key: str = Field(min_length=1, max_length=90)
    reason: str = Field(min_length=10, max_length=2000)
    correction_date: date
    evidence_reference: str = Field(min_length=10, max_length=1000)
    evidence_date: date
    corrected_minimum_wage_context: PayrollMinimumWageContext

    @model_validator(mode='after')
    def documentary_chronology(self):
        if self.evidence_date > self.correction_date:
            raise ValueError('Correction cannot precede its documentary evidence')
        return self

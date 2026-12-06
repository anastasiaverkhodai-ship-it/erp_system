"""Documented absence of an established salary, distinct from missing data."""
from datetime import date
from decimal import Decimal
from typing import Literal
from pydantic import BaseModel,ConfigDict,Field,model_validator
from app.schemas.payroll_sick_care_evidence import CareDocument

class MinimumInsuranceSalary(BaseModel):
    model_config=ConfigDict(extra='forbid')
    employment_contract_id: int = Field(gt=0)
    reason: Literal['salary_rate_not_established']
    effective_from: date
    effective_to: date | None = None
    work_fraction: Decimal = Field(gt=0,le=1,max_digits=7,decimal_places=6)
    salary_policy_document: CareDocument
    work_fraction_document: CareDocument

    @model_validator(mode='after')
    def interval(self):
        if self.effective_to is not None and self.effective_to<self.effective_from:
            raise ValueError('Invalid documented salary-policy interval')
        return self

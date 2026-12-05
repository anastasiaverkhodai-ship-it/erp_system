"""Documented valid reasons covering the complete ordinary reference period."""
from datetime import date, timedelta
from pydantic import BaseModel, ConfigDict, Field, model_validator
from app.schemas.payroll_short_insurance_earnings import ShortInsuranceExclusion

class ExcludedInsuranceReference(BaseModel):
    model_config = ConfigDict(extra='forbid')
    employment_contract_id: int = Field(gt=0)
    start: date
    end: date
    exclusions: list[ShortInsuranceExclusion] = Field(min_length=1, max_length=100)

    @model_validator(mode='after')
    def complete(self):
        if not 0 <= (self.end-self.start).days <= 365:
            raise ValueError('Excluded reference must cover at most twelve calendar months')
        covered=set()
        for item in self.exclusions:
            if not self.start <= item.start <= item.end <= self.end:
                raise ValueError('Absence document falls outside the reference period')
            if item.document.issued_on < item.end:
                raise ValueError('Absence confirmation predates its completed interval')
            day=item.start
            while day<=item.end:
                covered.add(day);day+=timedelta(days=1)
        if len(covered)!=(self.end-self.start).days+1:
            raise ValueError('Every reference day requires a documented valid exclusion')
        return self

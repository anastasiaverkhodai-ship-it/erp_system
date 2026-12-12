"""Explicit proof of full-time norms; no caller-entered new earnings/tax totals."""
from datetime import date
from typing import Annotated
from pydantic import BaseModel,ConfigDict,Field,model_validator
ID=Annotated[int,Field(gt=0,strict=True)]


class EmploymentExpansionNorm(BaseModel):
    model_config=ConfigDict(extra='forbid',str_strip_whitespace=True)
    employment_contract_id: ID
    full_time_norm_minutes: int=Field(gt=0,le=44640,strict=True)
    norm_reference: str=Field(min_length=8,max_length=500)


class EmploymentExpansionCreate(BaseModel):
    model_config=ConfigDict(extra='forbid',str_strip_whitespace=True)
    calculation_id: ID
    request_key: str=Field(min_length=8,max_length=90)
    correction_date: date
    reason: str=Field(min_length=10,max_length=4000)
    fresh_contract_norms: list[EmploymentExpansionNorm]=Field(min_length=1)

    @model_validator(mode='after')
    def distinct(self):
        identifiers=[item.employment_contract_id for item in self.fresh_contract_norms]
        if identifiers!=sorted(set(identifiers)):
            raise ValueError('Fresh employer norm evidence must have unique sorted contract membership')
        return self

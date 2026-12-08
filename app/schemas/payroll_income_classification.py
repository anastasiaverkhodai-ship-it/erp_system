"""Documented wage classification; existing date-only request payloads stay exact."""
from typing import Literal
from pydantic import BaseModel, ConfigDict, Field, model_validator
from app.schemas.payroll_income_dates import IncomeDateAmount


class IncomeClassificationCreate(BaseModel):
    model_config=ConfigDict(extra='forbid',str_strip_whitespace=True)
    version: Literal['payroll-income-classification-v1']='payroll-income-classification-v1'
    line_id: int=Field(gt=0,strict=True)
    request_key: str=Field(min_length=1,max_length=90)
    classification: Literal['ordinary_salary']
    document_reference: str=Field(min_length=10,max_length=1000)
    dates: list[IncomeDateAmount] | None=Field(default=None,min_length=1,max_length=31)

    @model_validator(mode='after')
    def distinct_dates(self):
        if self.dates is not None and len({row.income_date for row in self.dates})!=len(self.dates):
            raise ValueError('Classification earning dates must be distinct')
        return self

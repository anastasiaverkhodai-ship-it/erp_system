"""Documented actual earnings before the first completed reference month."""
from datetime import date, timedelta
from decimal import Decimal
from typing import Literal
from pydantic import BaseModel, ConfigDict, Field, model_validator, model_serializer
from app.schemas.payroll_sick_care_evidence import CareDocument


class ShortInsuranceExclusion(BaseModel):
    model_config=ConfigDict(extra='forbid')
    start: date
    end: date
    reason: Literal['temporary_incapacity','maternity_leave','childcare_leave_under3_or_medical_under6',
                    'unpaid_leave','employment_suspension_martial_law','military_service_without_average_pay']
    document: CareDocument
    leave_request_id: int | None = Field(default=None,gt=0,strict=True)

    @model_serializer(mode='wrap')
    def preserve_legacy_packet(self,handler):
        values=handler(self)
        if self.leave_request_id is None:
            values.pop('leave_request_id',None)
        return values

    @model_validator(mode='after')
    def interval(self):
        if self.end<self.start:
            raise ValueError('Invalid insurance exclusion interval')
        return self


class ShortInsuranceEarningsPeriod(BaseModel):
    model_config=ConfigDict(extra='forbid')
    start: date
    end: date
    contribution_bearing_earnings: Decimal = Field(ge=0,max_digits=18,decimal_places=2)
    document: CareDocument

    @model_validator(mode='after')
    def interval(self):
        if self.start>self.end or self.start.replace(day=1)!=self.end.replace(day=1):
            raise ValueError('Short earnings must be attributed within one calendar month')
        if self.document.issued_on<self.end:
            raise ValueError('Actual earnings document predates its completed interval')
        return self


class ShortInsuranceEarnings(BaseModel):
    model_config=ConfigDict(extra='forbid')
    employment_contract_id: int = Field(gt=0)
    periods: list[ShortInsuranceEarningsPeriod] = Field(min_length=1,max_length=2)
    exclusions: list[ShortInsuranceExclusion] = Field(default_factory=list,max_length=100)

    @model_validator(mode='after')
    def continuous(self):
        periods=sorted(self.periods,key=lambda item:item.start)
        if periods!=self.periods or any(b.start!=a.end+timedelta(days=1) for a,b in zip(periods,periods[1:])):
            raise ValueError('Short insurance earnings must cover a contiguous ordered interval')
        if len({period.start.replace(day=1) for period in periods})!=len(periods):
            raise ValueError('Use one documented earnings slice for each calendar month')
        if any(not periods[0].start<=item.start<=item.end<=periods[-1].end for item in self.exclusions):
            raise ValueError('Exclusion falls outside the actual earnings period')
        return self

    def excluded_dates(self):
        result=set()
        for exclusion in self.exclusions:
            day=exclusion.start
            while day<=exclusion.end:
                result.add(day);day+=timedelta(days=1)
        return result

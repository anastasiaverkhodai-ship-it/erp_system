from datetime import date
from decimal import Decimal
from typing import Literal
from pydantic import BaseModel,ConfigDict,Field,model_validator,model_serializer


class D6IntervalDocument(BaseModel):
    """Actual document and applicability verified with the owning D6 evidence."""
    model_config = ConfigDict(extra='forbid', str_strip_whitespace=True)
    document_reference: str = Field(min_length=10, max_length=500)
    valid_from: date
    valid_to: date

    @model_validator(mode='after')
    def ordered(self):
        if self.valid_to < self.valid_from:
            raise ValueError('Reversed D6 documentary scope')
        return self


class D6AttestationOrder(D6IntervalDocument):
    order_number: str = Field(min_length=1, max_length=500)
    order_date: date


class D6SeasonalProduction(D6IntervalDocument):
    # J0510611 / T1RXXXXG16 / SeazonColumn / DGSEAZON. A documented physical
    # code is not an inferred boolean and does not approve statutory meaning.
    issued_on: date
    code_candidate: int = Field(strict=True, ge=1, le=3)


class D6Interval(BaseModel):
    model_config=ConfigDict(extra='forbid',str_strip_whitespace=True)
    start_date:date
    end_date:date
    basis_reference:str=Field(min_length=10,max_length=500)
    basis_code_candidate:str|None=Field(default=None,min_length=1,max_length=30)
    unit:Literal['days','hours']
    quantity:Decimal=Field(gt=0,max_digits=10,decimal_places=3,allow_inf_nan=False)
    normal_quantity:Decimal=Field(gt=0,max_digits=10,decimal_places=3,allow_inf_nan=False)

    attestation: D6AttestationOrder | None = None
    seasonal_production: D6SeasonalProduction | None = None

    @model_serializer(mode='wrap')
    def retained_interval(self, handler):
        # Do not add null keys to documents recorded before this extension.
        values = handler(self)
        for key in ('attestation', 'seasonal_production'):
            if getattr(self, key) is None:
                values.pop(key, None)
        return values

    @model_validator(mode='after')
    def valid_interval(self):
        for source in (self.attestation, self.seasonal_production):
            if source and (source.valid_from > self.start_date or source.valid_to < self.end_date):
                raise ValueError('D6 document must cover the entire service interval')
        if self.end_date<self.start_date:raise ValueError('Reversed special-service interval')
        maximum=Decimal((self.end_date-self.start_date).days+1)*(24 if self.unit=='hours' else 1)
        if self.quantity>maximum:
            raise ValueError('Duration exceeds the documented calendar interval')
        return self


class D6EvidenceCreate(BaseModel):
    model_config=ConfigDict(extra='forbid',str_strip_whitespace=True)
    payroll_period_id:int=Field(gt=0,strict=True)
    employment_contract_id:int=Field(gt=0,strict=True)
    supersedes_id:int|None=Field(default=None,gt=0,strict=True)
    applies:bool=Field(strict=True)
    document_date:date
    document_reference:str=Field(min_length=10,max_length=500)
    intervals:list[D6Interval]=Field(default_factory=list,max_length=100)
    request_key:str=Field(min_length=8,max_length=120)

    @model_validator(mode='after')
    def applicable_evidence(self):
        if self.applies != bool(self.intervals):
            raise ValueError('Applicable service needs intervals; nonapplicability must have none')
        for interval in self.intervals:
            if ((interval.attestation and interval.attestation.order_date > self.document_date)
                    or (interval.seasonal_production and interval.seasonal_production.issued_on > self.document_date)):
                raise ValueError('D6 evidence cannot cite a later document')
        identities=[(x.start_date,x.end_date,x.basis_reference,x.basis_code_candidate) for x in self.intervals]
        if len(set(identities))!=len(identities):raise ValueError('Duplicate service interval')
        # Multiple legal grounds may describe the same calendar. Do not merge
        # or sum them as if that established statutory special-service codes.
        return self


class D6EvidenceReviewCreate(BaseModel):
    model_config=ConfigDict(extra='forbid',str_strip_whitespace=True)
    approved:bool=Field(strict=True)
    review_reference:str=Field(min_length=10,max_length=500)

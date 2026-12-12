"""Explicit proof of full-time norms; no caller-entered new earnings/tax totals."""
from datetime import date
from typing import Annotated, Literal
from pydantic import BaseModel,ConfigDict,Field,model_validator,model_serializer
ID=Annotated[int,Field(gt=0,strict=True)]


class EmploymentExpansionNorm(BaseModel):
    model_config=ConfigDict(extra='forbid',str_strip_whitespace=True)
    employment_contract_id: ID
    full_time_norm_minutes: int=Field(gt=0,le=44640,strict=True)
    norm_reference: str=Field(min_length=8,max_length=500)


class EmploymentRecoveryBasis(BaseModel):
    """References only. Actual amounts and ownership are reloaded at review."""
    model_config = ConfigDict(extra='forbid')
    actual_withholding_evidence_ids: list[ID] = Field(min_length=1, max_length=1)
    authority_evidence_id: ID

    @model_validator(mode='after')
    def require_distinct_documents(self):
        if self.authority_evidence_id in self.actual_withholding_evidence_ids:
            raise ValueError('Withholding and authority need distinct verified evidence')
        return self


class EmploymentRecoveryCaseCreate(EmploymentRecoveryBasis):
    """Internal command derived from the exact immutable expansion request."""
    kind: Literal['pcu_169_4_4'] = 'pcu_169_4_4'
    source_kind: Literal['employment_expansion'] = 'employment_expansion'
    employment_expansion_request_id: ID
    employee_id: ID
    assessed_on: date
    reason: str = Field(min_length=10, max_length=4000)
    request_key: str = Field(min_length=1, max_length=120)


class EmploymentExpansionCreate(BaseModel):
    model_config=ConfigDict(extra='forbid',str_strip_whitespace=True)
    calculation_id: ID
    request_key: str=Field(min_length=8,max_length=90)
    correction_date: date
    reason: str=Field(min_length=10,max_length=4000)
    fresh_contract_norms: list[EmploymentExpansionNorm]=Field(min_length=1)

    recovery_basis: EmploymentRecoveryBasis | None = None

    @model_serializer(mode='wrap')
    def retained_payload(self, handler):
        value = handler(self)
        if self.recovery_basis is None:
            value.pop('recovery_basis', None)
        return value

    @model_validator(mode='after')
    def distinct(self):
        identifiers=[item.employment_contract_id for item in self.fresh_contract_norms]
        if identifiers!=sorted(set(identifiers)):
            raise ValueError('Fresh employer norm evidence must have unique sorted contract membership')
        return self

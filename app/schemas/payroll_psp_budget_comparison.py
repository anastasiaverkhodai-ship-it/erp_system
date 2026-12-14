"""Private transcription of issuer records for comparison, never a settlement."""
from datetime import date
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator

from app.schemas.payroll_psp_recovery import ID


Digest = Annotated[str, Field(pattern=r'^[0-9a-f]{64}$')]
Amount = Annotated[str, Field(pattern=r'^(0|[1-9][0-9]{0,15})(\.[0-9]{1,2})?$')]
Reference = Annotated[str, Field(min_length=1, max_length=1000)]


class StrictRecord(BaseModel):
    model_config = ConfigDict(extra='forbid')


class PrincipalShare(StrictRecord):
    revision_id: ID
    principal: Amount


class BudgetCredit(StrictRecord):
    evidence_id: ID
    document_id: ID
    document_sha256: Digest
    taxpayer_identity: Reference
    declaration_reference: Reference
    payment_reference: Reference
    operation_reference: Reference
    credit_year: int = Field(strict=True, ge=2026, le=9999)
    credited_on: date
    operation: Literal['credit']
    principal: Amount
    penalty: Amount
    shares: list[PrincipalShare]

    @field_validator('credited_on', mode='before')
    @classmethod
    def calendar_day(cls, value):
        if type(value) is not str or date.fromisoformat(value).isoformat() != value:
            raise ValueError('Canonical credit date required')
        return value


class BudgetComparison(StrictRecord):
    reconciliation_sha256: Digest
    credits: list[BudgetCredit] = Field(min_length=1)

"""Inputs for retained internal XML; neither approval nor official filing."""
from datetime import date
from typing import Annotated, Literal
from pydantic import BaseModel, ConfigDict, Field, model_validator

ID = Annotated[int, Field(gt=0, strict=True)]


class RegulatoryArtifactHeader(BaseModel):
    model_config = ConfigDict(extra='forbid', str_strip_whitespace=True)
    filing_date: date
    report_number: int = Field(default=1, ge=1, le=999999, strict=True)
    territorial_code: str = Field(pattern=r'^UA[0-9]{17}$')
    director_identity: str = Field(pattern=r'^(?:[0-9]{10}|[А-ЩЬЮЯЄІЇҐ]{2}[0-9]{6}|[0-9]{9})$')
    director_name: str = Field(min_length=1, max_length=255)
    accountant_identity: str | None = Field(default=None, pattern=r'^(?:[0-9]{10}|[А-ЩЬЮЯЄІЇҐ]{2}[0-9]{6}|[0-9]{9})$')
    accountant_name: str | None = Field(default=None, min_length=1, max_length=255)
    # These supplied declarations are retained, never treated as legal authority.
    source_reference: str = Field(min_length=8, max_length=1000)

    @model_validator(mode='after')
    def paired(self):
        if (self.accountant_identity is None) != (self.accountant_name is None):
            raise ValueError('Accountant identifier and name must be supplied together')
        return self


class RegulatoryArtifactCreate(BaseModel):
    model_config = ConfigDict(extra='forbid', str_strip_whitespace=True)
    request_key: str = Field(min_length=8, max_length=120)
    document_type: Literal['original', 'new', 'correction'] = 'original'
    previous_artifact_id: ID | None = None
    header: RegulatoryArtifactHeader
    tax_office_code: str = Field(pattern=r'^[0-9]{4}$')
    document_number: int = Field(default=1, ge=1, le=999999, strict=True)
    identity_review_ids: dict[int, ID]

    @model_validator(mode='after')
    def chain(self):
        if not self.identity_review_ids or any(type(key) is not int or key <= 0 for key in self.identity_review_ids):
            raise ValueError('Exact reviewed employee identity membership required')
        if (self.document_type == 'original') != (self.previous_artifact_id is None):
            raise ValueError('An original has no predecessor; replacements require one')
        return self

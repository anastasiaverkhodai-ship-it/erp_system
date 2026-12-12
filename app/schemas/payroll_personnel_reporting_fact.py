"""Explicit documentary facts; no citizenship, sex or workplace defaults."""
from datetime import date
from typing import Annotated, Literal
from pydantic import BaseModel, ConfigDict, Field, StrictBool, model_validator

PositiveID = Annotated[int, Field(gt=0, strict=True)]


class StrictModel(BaseModel):
    model_config = ConfigDict(extra='forbid', str_strip_whitespace=True)


class PersonnelFactDocument(StrictModel):
    document_kind: Literal['identity_document', 'citizenship_record', 'employment_order', 'workplace_record']
    document_reference: str = Field(min_length=8, max_length=1000)
    document_number: str | None = Field(default=None, min_length=1, max_length=150)
    issued_on: date
    received_on: date
    source_kind: Literal['uploaded_copy', 'paper_archive']
    archive_reference: str | None = Field(default=None, min_length=8, max_length=1000)
    content_media_type: Literal['application/pdf', 'image/png', 'image/jpeg', 'text/plain'] | None = None

    @model_validator(mode='after')
    def consistent_document(self):
        if self.issued_on > self.received_on:
            raise ValueError('Document issue date cannot follow actual receipt')
        if self.source_kind == 'uploaded_copy':
            if self.content_media_type is None or self.archive_reference is not None:
                raise ValueError('Uploaded copy requires its media type and no paper archive claim')
        elif self.archive_reference is None or self.content_media_type is not None:
            raise ValueError('Paper evidence requires its actual archive location')
        return self


class PersonnelReportingFactCreate(StrictModel):
    request_key: str = Field(min_length=8, max_length=120)
    fact_kind: Literal['citizenship', 'gender', 'nonfixed_work_time', 'new_workplace']
    value: StrictBool | Literal['Ж', 'Ч']
    workplace_created_on: date | None = None
    employment_contract_id: PositiveID | None = None
    employment_event_id: PositiveID | None = None
    valid_from: date
    valid_to: date
    supersedes_id: PositiveID | None = None
    correction_reason: str | None = Field(default=None, min_length=10, max_length=1000)
    document: PersonnelFactDocument

    @model_validator(mode='after')
    def consistent_fact(self):
        if self.valid_to < self.valid_from:
            raise ValueError('Fact applicability interval is reversed')
        if (self.fact_kind == 'gender') != isinstance(self.value, str):
            raise ValueError('Gender needs its documented reporting value; all other facts need explicit boolean')
        if self.fact_kind in {'citizenship', 'gender'}:
            if self.employment_contract_id is not None or self.employment_event_id is not None:
                raise ValueError('Identity facts belong to the employee, not a selected contract/event')
            if self.document.document_kind not in {'identity_document', 'citizenship_record'}:
                raise ValueError('Identity or citizenship documentary source required')
        else:
            if self.employment_contract_id is None:
                raise ValueError('Workplace facts require the actual contract')
            if self.document.document_kind not in {'employment_order', 'workplace_record'}:
                raise ValueError('Employment or workplace documentary source required')
        if self.fact_kind == 'new_workplace':
            if self.employment_event_id is None:
                raise ValueError('Workplace creation/noncreation needs the actual hire or transfer event')
            if bool(self.value) != (self.workplace_created_on is not None):
                raise ValueError('A documented new workplace needs its real creation date; explicit noncreation has none')
            if self.workplace_created_on and self.workplace_created_on > self.valid_from:
                raise ValueError('Workplace fact cannot apply before workplace creation')
        elif self.workplace_created_on is not None:
            raise ValueError('Creation date belongs only to a new-workplace fact')
        if (self.supersedes_id is None) != (self.correction_reason is None):
            raise ValueError('Correction needs both its actual predecessor and documentary reason')
        return self


class PersonnelReportingFactReview(StrictModel):
    decision: Literal['approved', 'rejected']
    review_reference: str = Field(min_length=10, max_length=1000)

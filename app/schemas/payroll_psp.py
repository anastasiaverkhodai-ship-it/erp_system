"""Typed documentary facts for independently reviewed PSP claims."""
from datetime import date
from typing import Annotated, Literal
from pydantic import BaseModel, ConfigDict, Field, StrictBool, model_validator
from app.services.payroll_psp_resolver import Category, DocumentKind, EventKind, STATUS

PositiveID = Annotated[int, Field(gt=0, strict=True)]


class StrictModel(BaseModel):
    model_config = ConfigDict(extra='forbid', str_strip_whitespace=True)


class PSPDocumentCreate(StrictModel):
    request_key: str = Field(min_length=1, max_length=120)
    document_kind: DocumentKind
    subject_key: str = Field(default='employee', min_length=1, max_length=100)
    issued_on: date
    received_on: date
    valid_from: date | None = None
    valid_to: date | None = None
    valid_to_reason: Literal['age18', 'review_due', 'status_loss', 'other'] | None = None
    document_number: str | None = Field(default=None, min_length=1, max_length=150)
    internal_registration_id: str = Field(min_length=1, max_length=150)
    source_kind: Literal['uploaded_copy', 'paper_archive', 'existing_tax_evidence']
    archive_reference: str | None = Field(default=None, min_length=8, max_length=1000)
    content_media_type: Literal['application/pdf', 'image/png', 'image/jpeg', 'text/plain'] | None = None
    existing_tax_evidence_id: int | None = Field(default=None, gt=0, strict=True)

    @model_validator(mode='after')
    def consistent(self):
        if self.issued_on > self.received_on or (self.valid_from and self.valid_to and self.valid_from > self.valid_to):
            raise ValueError('Document issue/receipt/validity dates do not reconcile')
        if self.valid_to_reason and self.valid_to is None:
            raise ValueError('Expiry reason requires a real document expiry date')
        if self.source_kind == 'uploaded_copy':
            if self.content_media_type is None or self.archive_reference or self.existing_tax_evidence_id:
                raise ValueError('Uploaded copy requires content type and cannot impersonate another source')
        elif self.source_kind == 'paper_archive':
            if self.archive_reference is None or self.content_media_type or self.existing_tax_evidence_id:
                raise ValueError('Paper original requires a real archive location')
        elif self.existing_tax_evidence_id is None or self.content_media_type or self.archive_reference:
            raise ValueError('Existing evidence mode requires only its native evidence reference')
        return self


class PSPChildFacts(StrictModel):
    key: str = Field(min_length=1, max_length=100)
    born_on: date
    relationship: Literal['parent', 'guardian', 'trustee']
    was_maintained_in_eligible_period: StrictBool
    disabled_during_eligible_period: StrictBool
    document_ids: list[PositiveID] = Field(min_length=1)


class PSPGroundFacts(StrictModel):
    category: Category
    status: str = Field(default='', max_length=100)
    document_ids: list[PositiveID] = Field(default_factory=list)
    child_keys: list[str] = Field(default_factory=list)
    began_on: date | None = None
    not_in_registered_marriage: StrictBool | None = None

    @model_validator(mode='after')
    def category_status(self):
        if self.category in STATUS and self.status not in STATUS[self.category]:
            raise ValueError('Unknown or inapplicable factual category status')
        if self.category == Category.SINGLE_PARENT:
            if self.status not in {'single_mother', 'single_father', 'widow', 'widower', 'guardian', 'trustee'}:
                raise ValueError('Classified single-parent or guardian status required')
            if self.not_in_registered_marriage is None:
                raise ValueError('Actual registered-marriage fact is required')
        elif self.not_in_registered_marriage is not None:
            raise ValueError('Marital predicate is specific to the single-parent category')
        return self


class PSPEventFacts(StrictModel):
    kind: EventKind
    occurred_on: date
    subject_key: str = Field(default='employee', min_length=1, max_length=100)
    category: Category | None = None
    document_ids: list[PositiveID] = Field(min_length=1)


class PSPClaimFacts(StrictModel):
    application_document_id: int = Field(gt=0, strict=True)
    employer_elected: StrictBool
    grounds: list[PSPGroundFacts] = Field(min_length=1, max_length=14)
    children: list[PSPChildFacts] = Field(default_factory=list)
    threshold_multiplier_elected: StrictBool = False
    other_parent_not_using_multiplier: StrictBool | None = None
    prohibited_simultaneous_budget_income: StrictBool
    events: list[PSPEventFacts] = Field(default_factory=list)

    @model_validator(mode='after')
    def membership(self):
        if len({ground.category for ground in self.grounds}) != len(self.grounds):
            raise ValueError('Duplicate category in one factual claim')
        keys = {child.key for child in self.children}
        if len(keys) != len(self.children):
            raise ValueError('Duplicate child identity')
        for ground in self.grounds:
            if len(set(ground.child_keys)) != len(ground.child_keys) or not set(ground.child_keys) <= keys:
                raise ValueError('Category has invalid child membership')
        for group in [*self.grounds, *self.children, *self.events]:
            if (any(type(identifier) is not int or identifier <= 0 for identifier in group.document_ids)
                    or len(set(group.document_ids)) != len(group.document_ids)):
                raise ValueError('Document references must be distinct positive IDs')
        for event in self.events:
            if event.subject_key != 'employee' and event.subject_key not in keys:
                raise ValueError('Event refers to an unknown child')
        if self.threshold_multiplier_elected and self.other_parent_not_using_multiplier is not True:
            raise ValueError('Child threshold election requires an explicit verified declaration')
        return self


class PSPClaimCreate(StrictModel):
    request_key: str = Field(min_length=1, max_length=120)
    supersedes_id: int | None = Field(default=None, gt=0, strict=True)
    received_on: date
    event_kind: Literal['application', 'change', 'withdrawal', 'status_event', 'violation_notice', 'restoration_evidence']
    facts: PSPClaimFacts


class PSPClaimReviewCreate(StrictModel):
    decision: Literal['approved', 'rejected']
    review_month: date
    review_reference: str = Field(min_length=10, max_length=1000)

    @model_validator(mode='after')
    def month(self):
        if self.review_month.day != 1:
            raise ValueError('Review income month must start on its first day')
        return self

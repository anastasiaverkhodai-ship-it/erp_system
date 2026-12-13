"""Internal decisions about a dated statutory mapping candidate, never tax filings."""

import base64
import binascii
from datetime import date, datetime
from hashlib import sha256
from typing import Annotated, Literal
from zoneinfo import ZoneInfo

from pydantic import (
    BaseModel, ConfigDict, Field, StrictBool, StringConstraints,
    computed_field, field_validator, model_validator,
)


Mode = Literal["written_only", "oral_or_written"]
Month = Annotated[str, StringConstraints(pattern=r"^[0-9]{4}-(0[1-9]|1[0-2])$")]
MAX_DOCUMENT = 5 * 1024 * 1024


class ReviewCommand(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    request_key: str = Field(min_length=1, max_length=120, pattern=r"^[A-Za-z0-9_.:-]+$")
    expected_policy_id: int | None = Field(strict=True, gt=0, le=2147483647)
    reason: str = Field(min_length=3, max_length=3000)

    @field_validator("*", mode="before")
    @classmethod
    def no_nul(cls, value):
        if isinstance(value, str) and "\0" in value:
            raise ValueError("Invalid text")
        return value


class ReviewPolicyChange(ReviewCommand):
    mode: Mode


class MappingDecision(ReviewCommand):
    method: Literal["oral", "written"]
    manifest_sha256: str = Field(pattern=r"^[a-f0-9]{64}$")
    reviewed_commit: str = Field(pattern=r"^[a-f0-9]{40}$")
    reviewer_name: str = Field(min_length=2, max_length=180)
    reviewer_ref: str = Field(min_length=1, max_length=160)
    role: str = Field(min_length=2, max_length=180)
    competence_ref: str = Field(min_length=1, max_length=500)
    authority_ref: str = Field(min_length=1, max_length=500)
    independence_confirmed: StrictBool
    personal_attestation: StrictBool
    review_date: date
    income_months: list[Month] = Field(min_length=1, max_length=120)
    decision: Literal["approve", "reject"]
    field_ids: list[Annotated[str, StringConstraints(
        pattern=r"^(d1|4df|d5|d6):[a-z_]+:[A-Z0-9]+$", max_length=96
    )]] = Field(min_length=1, max_length=205)
    applicable_from: date
    applicable_through: date | None = None
    signed_decision_sha256: str | None = Field(default=None, pattern=r"^[0-9a-f]{64}$")
    signed_document_base64: str | None = Field(
        default=None, max_length=4 * ((MAX_DOCUMENT + 2) // 3), exclude=True, repr=False
    )

    @field_validator("review_date", "applicable_from", "applicable_through", mode="before")
    @classmethod
    def explicit_day(cls, value):
        if value is not None and type(value) is not date:
            if not isinstance(value, str) or date.fromisoformat(value).isoformat() != value:
                raise ValueError("Use YYYY-MM-DD")
        return value

    @field_validator("income_months", "field_ids")
    @classmethod
    def unique_scope(cls, values):
        if len(set(values)) != len(values) or any(v.startswith("0000-") for v in values):
            raise ValueError("Invalid or duplicate review scope")
        return sorted(values)

    @model_validator(mode="after")
    def check_review(self):
        if not self.independence_confirmed or not self.personal_attestation:
            raise ValueError("Independent review and personal confirmation required")
        if self.review_date > datetime.now(ZoneInfo("Europe/Kyiv")).date():
            raise ValueError("Future review date")
        if self.applicable_through and self.applicable_through < self.applicable_from:
            raise ValueError("Reversed effective interval")
        if self.method == "oral":
            if self.signed_decision_sha256 is not None or self.signed_document_base64 is not None:
                raise ValueError("Oral evidence cannot be presented as a signed file")
        else:
            if not self.signed_decision_sha256 or not self.signed_document_base64:
                raise ValueError("Written review needs the signed original and its digest")
            try:
                raw = base64.b64decode(self.signed_document_base64, validate=True)
            except (ValueError, binascii.Error):
                raise ValueError("Invalid document encoding") from None
            if (not raw or len(raw) > MAX_DOCUMENT
                    or sha256(raw).hexdigest() != self.signed_decision_sha256):
                raise ValueError("Document and digest do not match")
        return self


class ReviewEventRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    company_id: int | None = None
    actor_id: int
    kind: Literal["policy", "oral", "written"]
    mode: Mode
    policy_id: int | None
    payload: dict
    created_at: datetime

    @computed_field
    @property
    def scope(self) -> Literal["phase13_product", "company"]:
        return "phase13_product" if self.company_id is None else "company"


class ProfileSelection(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    profiles: list[Literal["manager", "observer", "oral", "written"]] = Field(max_length=4)
    expected_revision: str = Field(pattern=r"^[a-f0-9]{64}$")
    reason: str = Field(min_length=3, max_length=500)

    @model_validator(mode="after")
    def check_selection(self):
        if len(set(self.profiles)) != len(self.profiles) or "\0" in self.reason:
            raise ValueError("Invalid profile selection")
        return self

"""Transport contract for an internal annex. Company and report come from the URL."""
from base64 import b64decode, b64encode
from hashlib import sha256
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator


Digest = Annotated[str, Field(pattern=r"^[a-f0-9]{64}$")]
Key = Annotated[str, Field(min_length=8, max_length=120, pattern=r"^[A-Za-z0-9_.:-]+$")]
Positive = Annotated[int, Field(gt=0, le=2147483647)]
Cell = Annotated[str, Field(max_length=4000)] | int | None
Row = Annotated[dict[str, Cell], Field(min_length=1, max_length=100)]
Rows = Annotated[list[Row], Field(min_length=1, max_length=10000)]
Code = Annotated[str, Field(pattern=r"^[0-9]{4}$")]


class StrictInput(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid", hide_input_in_errors=True)


class Evidence(StrictInput):
    reference: str = Field(min_length=1, max_length=500)
    sha256: Digest
    content_base64: str = Field(min_length=4, max_length=5_333_336, repr=False, exclude=True)

    def decode(self):
        raw = b64decode(self.content_base64, validate=True)
        if (not raw.strip() or len(raw) > 4_000_000 or sha256(raw).hexdigest() != self.sha256
                or b64encode(raw).decode("ascii") != self.content_base64):
            raise ValueError("Invalid archive evidence")
        return dict(self.model_dump(), content=raw)


class Receipt(Evidence):
    document_sha256: Digest
    received_on: str


class Deadline(Evidence):
    reporting_month: str
    due_on: str


class Succession(Evidence):
    predecessor_tax_number: str
    successor_tax_number: str
    effective_on: str


class Previous(StrictInput):
    reporting_month: str
    header: Row
    tax_office_code: Code
    document_number: int = Field(ge=1, le=999999)
    rows: Rows


class AnnexSources(StrictInput):
    kind: Literal["d1", "d5", "d6"]
    declaration: Row
    rows: Rows
    tax_office_code: Code
    report_type: Literal["original", "new", "correction"] = "original"
    document_number: int | None = Field(default=None, ge=1, le=999999)
    original: Previous | None = None
    receipt: Receipt | None = None
    deadline: Deadline | None = None
    succession: Succession | None = None

    @model_validator(mode="after")
    def check_branch(self):
        if self.document_number is None and "document_number" in self.model_fields_set:
            raise ValueError("Missing number")
        if self.report_type == "original":
            if self.model_fields_set & {"original", "receipt", "deadline", "succession"}:
                raise ValueError("Unexpected history for original")
        elif not (self.original and self.receipt and self.deadline):
            raise ValueError("Missing original or supporting documents")
        elif self.succession and self.report_type != "correction":
            raise ValueError("Invalid succession branch")
        return self

    def inputs(self):
        data = self.model_dump(exclude={"receipt", "deadline", "succession"}, exclude_unset=True)
        for key in ("receipt", "deadline", "succession"):
            evidence = getattr(self, key)
            if evidence:
                data[key] = evidence.decode()
        return data


class Preview(StrictInput):
    sources: AnnexSources


class SaveArchive(Preview):
    request_key: Key
    expected_archive_sha256: Digest


class Replay(Preview):
    trusted_sha256: Digest


class PersonnelCheck(StrictInput):
    personnel_report_id: Positive
    trusted_sha256: Digest
    correction_snapshot_id: Positive | None = None


class NativeScope(StrictInput):
    personnel_report_id: Positive
    correction_snapshot_id: Positive | None = None


class D1Supplement(StrictInput):
    row_no: int = Field(ge=1, le=10000)
    row_sha256: Digest
    insured_category: str = Field(pattern=r"^[1-9][0-9]{0,2}$")
    special_service: int = Field(ge=0, le=1)


class NativePreview(NativeScope):
    comparison_sha256: Digest
    declaration: Row
    tax_office_code: Code
    document_number: int = Field(default=1, ge=1, le=999999)
    supplements: list[D1Supplement] = Field(default_factory=list, max_length=10000)


class NativeSave(NativePreview):
    request_key: Key
    expected_archive_sha256: Digest


class NativeReplay(NativePreview):
    trusted_sha256: Digest

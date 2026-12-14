"""Only routing decisions may be supplied. Amounts and signs come from the ledger."""
from typing import Annotated, Literal, Self
from unicodedata import category, normalize

from pydantic import BeforeValidator, Field, model_validator

from app.schemas.profit_tax import Day, Digest, Revision, RowId, StrictInput


def _text(value):
    if not isinstance(value, str) or any(category(char).startswith("C") for char in value):
        raise ValueError("Invalid text")
    return " ".join(normalize("NFC", value).split())


class CenterInput(Revision):
    code: Annotated[str, Field(pattern=r"^[A-ZА-ЯІЇЄҐ0-9._-]{1,32}$"), BeforeValidator(lambda x: _text(x).upper())]
    name: Annotated[str, Field(min_length=1, max_length=160), BeforeValidator(_text)]
    kind: Literal["cost", "profit"]
    department_id: RowId | None = None
    active: bool = True


class Target(StrictInput):
    center_id: RowId
    weight: Annotated[int, Field(gt=0, le=1_000_000_000)] | None = None


class Assignment(StrictInput):
    account_id: RowId | None = None
    journal_line_id: RowId | None = None
    behavior: Literal["fixed", "variable"] | None = None
    method: Literal["direct", "weights", "revenue", "direct_cost"]
    targets: list[Target] = Field(min_length=1, max_length=500)

    @model_validator(mode="after")
    def valid(self) -> Self:
        if bool(self.account_id) == bool(self.journal_line_id):
            raise ValueError("Choose one source")
        if len(set(t.center_id for t in self.targets)) != len(self.targets):
            raise ValueError("Duplicate center")
        if (self.method == "direct") != (len(self.targets) == 1):
            raise ValueError("Direct versus shared")
        if any((t.weight is not None) != (self.method == "weights") for t in self.targets):
            raise ValueError("Check basis")
        return self


class ReportInput(StrictInput):
    start: Day
    end: Day
    include_departments: bool = False
    assignments: list[Assignment] = Field(default_factory=list, max_length=5000)

    @model_validator(mode="after")
    def valid(self) -> Self:
        if self.end < self.start:
            raise ValueError("Check dates")
        if len({(a.account_id, a.journal_line_id) for a in self.assignments}) != len(self.assignments):
            raise ValueError("Duplicate assignment")
        return self


class Review(StrictInput):
    report: ReportInput
    expected_digest: Digest


class SaveReport(Revision):
    report: ReportInput
    expected_digest: Digest

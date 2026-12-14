"""Only operator-sourced requisites for an unsigned, local file package."""
from typing import Annotated, Literal

from pydantic import Field, model_validator

from app.schemas.profit_tax import Day, Digest, Reference, RowId, StrictInput


TaxId = Annotated[str, Field(pattern=r"^[0-9]{10}$")]


class XmlExport(StrictInput):
    report_digest: Digest
    edrpou: Annotated[str, Field(pattern=r"^[0-9]{8}$")]
    kved: Annotated[str, Field(pattern=r"^[0-9]{2}[.][0-9]{2}$")]
    address: Reference
    zip_code: Annotated[str, Field(pattern=r"^[0-9]{5}$")]
    authority_code: Annotated[str, Field(pattern=r"^[0-9]{4}$")]
    authority_name: Reference
    director: Reference
    director_tax_id: TaxId
    accountant: Reference | None = None
    accountant_tax_id: TaxId | None = None
    financials: Literal["interim", "full", "small", "micro"]
    financials_reference: Reference
    filled_on: Day
    status: Literal["regular", "replacement", "correction"]
    number: Annotated[int, Field(ge=1, le=1)]  # One document of each form in this scope.
    sequence: Annotated[int, Field(ge=0, le=99)]
    accepted_draft_id: RowId | None = None
    receipt: Reference | None = None
    confirmed: bool
    relief_confirmed: bool = False

    @model_validator(mode="after")
    def consistent(self):
        if (self.accountant is None) != (self.accountant_tax_id is None):
            raise ValueError("Check signatory")
        if any(value is not None and not int(value) for value in (
                self.edrpou, self.authority_code, self.zip_code, self.director_tax_id, self.accountant_tax_id)):
            raise ValueError("Empty identifier")
        if self.accountant_tax_id == self.director_tax_id:
            raise ValueError("Indicate the sole signatory only once")
        changed = self.status != "regular"
        if (changed != (self.accepted_draft_id is not None) or changed != bool(self.receipt)
                or changed != bool(self.sequence)):
            raise ValueError("Check the correction basis and sequence")
        if self.relief_confirmed and self.status != "correction":
            raise ValueError("Unexpected correction basis")
        return self

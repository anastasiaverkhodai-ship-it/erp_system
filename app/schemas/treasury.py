"""Only planning choices and existing company identifiers come from the client."""
from typing import Annotated, Literal, Self

from pydantic import BeforeValidator, Field, model_validator

from app.schemas.budget import Amount
from app.schemas.management import _text
from app.schemas.profit_tax import Day, Key, Reference, RowId, StrictInput


class Horizon(StrictInput):
    days: int = Field(default=30, ge=1, le=90)
    minimum: Amount = "0.00"


class Request(StrictInput):
    request_key: Key
    kind: Literal["bank", "cash"]
    resource_id: RowId
    counterparty_id: RowId
    number: Annotated[str, Field(min_length=1, max_length=32), BeforeValidator(_text)]
    direction: Literal["incoming", "outgoing"]
    payment_date: Day
    amount: Annotated[str, Field(pattern=r"^(?:0|[1-9][0-9]{0,13})(?:[.][0-9]{1,2})?$")]
    description: Reference

    @model_validator(mode="after")
    def positive(self) -> Self:
        if not int(self.amount.replace(".", "")):
            raise ValueError("Amount must be positive")
        return self


class Decision(StrictInput):
    request_key: Key
    action: Literal["submit", "approve", "reject", "withdraw", "confirm", "confirm_match"]
    statement_line_id: RowId | None = None
    reason: Reference | None = None

    @model_validator(mode="after")
    def check_reason(self) -> Self:
        if (self.action == "confirm_match") != (self.statement_line_id is not None):
            raise ValueError("Confirm the specific statement line")
        if (self.action in ("reject", "withdraw")) != (self.reason is not None):
            raise ValueError("Give a reason for rejection or withdrawal")
        return self


class Match(StrictInput):
    request_key: Key
    line_id: RowId
    payment_id: RowId

"""Only original document facts are accepted from a user. Rates and book values are server-side."""
from decimal import Decimal
from typing import Annotated, Literal

from pydantic import Field, model_validator

from app.schemas.profit_tax import Day, Digest, Key, Money, Reference, RowId, StrictInput


Currency = Literal["USD", "EUR", "UAH"]
Amount = Annotated[Money, Field(gt=Decimal(0), le=Decimal("9999999999999999.99"))]


class Cutoff(StrictInput):
    day: Day


class Quote(Cutoff):
    source: Currency
    target: Currency
    amount: Amount


class Operation(Cutoff):
    code: Literal["USD", "EUR"]
    reference: Annotated[Reference, Field(max_length=120)]
    request_key: Key
    kind: Literal["receivable", "payable", "settle", "buy", "sell", "revalue", "reverse", "match", "opening"]
    bank_id: RowId | None = None
    uah_bank_id: RowId | None = None
    account_id: RowId | None = None
    counterparty_id: RowId | None = None
    amount: Amount | None = None
    actual_uah: Amount | None = None
    debt_id: RowId | None = None
    opening_line_id: RowId | None = None
    statement_line_id: RowId | None = None
    event_id: RowId | None = None

    @model_validator(mode="after")
    def fields_for_action(self):
        required = {
            "receivable": {"amount", "account_id", "counterparty_id"},
            "payable": {"amount", "account_id", "counterparty_id"},
            "settle": {"amount", "bank_id", "debt_id"},
            "buy": {"amount", "bank_id", "uah_bank_id", "actual_uah"},
            "sell": {"amount", "bank_id", "uah_bank_id", "actual_uah"},
            "opening": {"amount", "opening_line_id"},
            "match": {"event_id", "statement_line_id"},
            "revalue": set(),
            "reverse": {"event_id"},
        }
        if self.kind == "opening" and "counterparty_id" in self.model_fields_set:
            required[self.kind].add("counterparty_id")
        if self.kind in ("buy", "sell") and "statement_line_id" in self.model_fields_set:
            required[self.kind].add("statement_line_id")
        optional = set.union(*required.values())
        if self.model_fields_set & optional != required[self.kind] or any(
                getattr(self, field) is None for field in required[self.kind]):
            raise ValueError("Check the original document fields")
        return self


class Post(Operation):
    hash: Digest

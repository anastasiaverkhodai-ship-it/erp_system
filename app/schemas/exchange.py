"""Restricted input. No URL, recipient, callback, user ID or key material supplied by the sender."""
from typing import Annotated, Literal

from pydantic import Field, model_validator

from app.schemas.profit_tax import StrictInput, Key, RowId

Kind = Literal["bank_statement", "trade", "counterparty", "payment", "edi", "tax", "receipt"]
Channel = Literal["api", "webhook", "email"]
Signer = Annotated[str, Field(pattern=r"^[A-Za-z0-9._-]{1,60}$")]


class FileRequest(StrictInput):
    flow: Literal["import", "export"]
    kind: Kind
    target_id: RowId | None = None
    content: Annotated[str, Field(min_length=4, max_length=873816)] | None = None
    request_key: Key

    @model_validator(mode="after")
    def check_fields(self):
        if self.flow == "export":
            if self.content is not None or not self.target_id or self.kind in ("tax", "receipt"):
                raise ValueError()
        elif not self.content or (self.kind in ("bank_statement", "receipt")) != bool(self.target_id):
            raise ValueError()
        return self


class Verification(StrictInput):
    file_id: RowId
    key_id: Signer
    signature: Annotated[str, Field(min_length=88, max_length=88)]
    request_key: Key


class Send(StrictInput):
    file_id: RowId
    channel: Channel
    request_key: Key


class Retry(StrictInput):
    delivery_id: RowId
    request_key: Key


class Receipt(StrictInput):
    format: Literal["erp.receipt.v1"]
    key_id: Signer
    receipt_id: Key
    state: Literal["received", "rejected"]
    signature: Annotated[str, Field(min_length=88, max_length=88)]

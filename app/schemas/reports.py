"""Only supported reports and their typed dimensions can be requested."""
from typing import Literal

from pydantic import model_validator

from app.schemas.profit_tax import Day, Digest, RowId, StrictInput


FILTERS = {
    "cash": ("account_id",),
    "statement": ("counterparty_id", "side"),
    "aging": ("counterparty_id", "side"),
    "sales": ("product_id", "counterparty_id"),
    "stock": ("warehouse_id", "product_id"),
    "movements": ("warehouse_id", "product_id"),
    "trial": ("account_id",),
    "ledger": ("account_id",),
    "vat": (),
    "management": (),
}


class Report(StrictInput):
    kind: Literal["cash", "statement", "aging", "sales", "stock", "movements", "trial", "ledger", "vat", "management"]
    start: Day
    end: Day
    product_id: RowId | None = None
    warehouse_id: RowId | None = None
    counterparty_id: RowId | None = None
    account_id: RowId | None = None
    side: Literal["customer", "supplier"] | None = None

    @model_validator(mode="after")
    def check_request(self):
        if not 0 <= (self.end - self.start).days <= 365:
            raise ValueError("Check accounting period")
        for key in self.model_fields_set - {"kind", "start", "end", "hash"}:
            if key not in FILTERS[self.kind] or getattr(self, key) is None:
                raise ValueError("Unsupported dimension")
        return self


class Export(Report):
    hash: Digest

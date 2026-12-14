"""Only an administrator can propose a new limit. All amounts in requests are strings."""
from decimal import Decimal
from typing import Annotated, Literal

from pydantic import Field, model_validator

from app.schemas.profit_tax import Digest, Key, Reference, RowId, StrictInput


class Decision(StrictInput):
    kind: Literal["policy", "payment", "trade", "warehouse", "period"]
    action: Literal["propose", "submit", "approve", "allow", "reject", "withdraw"]
    target_id: RowId
    reason: Reference
    request_key: Key
    hash: Digest
    rule_id: RowId | None = None
    limit: Annotated[str, Field(pattern=r"^(?:0|[1-9][0-9]{0,13})(?:[.][0-9]{1,2})?$")] | None = None

    @model_validator(mode="after")
    def validate_limit(self):
        if "rule_id" in self.model_fields_set and (
                self.kind != "warehouse" or self.action != "submit" or self.rule_id is None):
            raise ValueError("A rule can only be chosen for a warehouse submission")
        if self.action == "propose":
            if self.kind != "policy" or not self.limit or Decimal(self.limit) <= 0:
                raise ValueError("A proposal must include a positive UAH amount")
        elif "limit" in self.model_fields_set:
            raise ValueError("Only a proposal can specify a limit")
        return self

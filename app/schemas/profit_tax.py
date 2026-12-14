"""Only supported facts can be supplied. Books, tax and rates come from ERP."""
from datetime import date
from decimal import Decimal
import re
from typing import Annotated, Literal
from unicodedata import category, normalize

from pydantic import BaseModel, BeforeValidator, ConfigDict, Field, model_validator


def _reference(value):
    if not isinstance(value, str) or any(category(c).startswith("C") for c in value):
        raise ValueError("Invalid reference")
    return " ".join(normalize("NFC", value).split())


def _money(value):
    if type(value) not in (str, int, Decimal) or not re.fullmatch(
            r"(?:0|[1-9][0-9]{0,15})(?:[.][0-9]{1,2})?", str(value)):
        raise ValueError("Use an exact nonnegative hryvnia amount")
    return Decimal(value)


def _day(value):
    if type(value) is date:
        return value
    if not isinstance(value, str) or not re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", value):
        raise ValueError("Use YYYY-MM-DD")
    return date.fromisoformat(value)


Reference = Annotated[str, Field(min_length=3, max_length=240), BeforeValidator(_reference)]
Money = Annotated[Decimal, BeforeValidator(_money)]
Day = Annotated[date, BeforeValidator(_day)]
RowId = Annotated[int, Field(strict=True, gt=0, le=2147483647)]
Key = Annotated[str, Field(pattern=r"^[A-Za-z0-9._:-]{8,100}$")]
Digest = Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]


class StrictInput(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


class Revision(StrictInput):
    request_key: Key
    replaces_id: RowId | None = None
    reason: Reference | None = None

    @model_validator(mode="after")
    def correction_reason(self):
        if (self.replaces_id is None) != (self.reason is None):
            raise ValueError("A correction must identify the earlier record and a reason")
        return self


class ProfileCreate(Revision):
    tax_year: Literal[2026]
    regime: Literal["standard_resident"]
    prior_income: Money
    source: Reference


class AssetInput(StrictInput):
    asset_id: RowId
    tax_group: Literal[4, 5, 6]
    business_use: bool
    no_special_rules: bool
    source: Reference


class Difference(StrictInput):
    kind: Literal["increase", "decrease", "loss", "140.4.8", "140.5.16", "140.6",
                  "140.6.1", "140.6.3", "provision_create", "provision_use", "provision_reduce"]
    asset_id: RowId | None = None
    grant_limit: Annotated[int, Field(gt=0, lt=10**16)] | None = None
    amount: Annotated[int, Field(gt=0, lt=10**16)]
    source: Reference
    line: Reference


class Calculate(StrictInput):
    profile_id: RowId
    period_end: Day
    differences_mode: Literal["all", "waiver"]
    waiver_source: Reference | None = None
    adjustments: list[Difference] = Field(max_length=250)
    assets: list[AssetInput] = Field(default_factory=list)
    differences_checked: bool
    previous_draft_id: RowId | None = None

    @model_validator(mode="after")
    def confirm_scope(self):
        waived = self.differences_mode == "waiver"
        if not self.differences_checked or waived != bool(self.waiver_source):
            raise ValueError("Check differences and the decision for any waiver")
        if waived and (self.assets or any(a.kind in ("increase", "decrease")
                                           or a.kind.startswith("provision_") for a in self.adjustments)):
            raise ValueError("Check mandatory exceptions to the waiver")
        if any((a.asset_id is not None) != (a.kind == "140.6.3") for a in self.adjustments):
            raise ValueError("Check asset identifier for 3.1.17")
        if any(a.grant_limit is not None and a.kind != "140.5.16" for a in self.adjustments):
            raise ValueError("Grant amount outside grant expenses")
        if len({a.asset_id for a in self.assets}) != len(self.assets):
            raise ValueError("Duplicate fixed asset")
        keys = {(a.source.casefold(), a.line.casefold()) for a in self.adjustments}
        if len(keys) != len(self.adjustments):
            raise ValueError("Duplicate difference source line")
        return self


class SaveDraft(Revision):
    calculation: Calculate
    expected_digest: Digest


class AssetReview(AssetInput):
    profile_id: RowId
    end: Day


class PostAccrual(StrictInput):
    expected_digest: Digest
    prior_posting_id: RowId | None
    source: Reference
    confirmed: bool
    request_key: Key

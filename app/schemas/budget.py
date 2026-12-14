"""One full calendar year in UAH. Partial input must never imply zero."""
from typing import Annotated, Self

from pydantic import BeforeValidator, Field, model_validator

from app.schemas.management import _text
from app.schemas.profit_tax import Revision, RowId, StrictInput


# Monetary amounts always cross the API boundary as exact decimal strings.
Amount = Annotated[str, Field(pattern=r"^(?:0|[1-9][0-9]{0,15})(?:[.][0-9]{1,2})?$")]
Month = Annotated[int, Field(ge=1, le=12)]
METRICS = ("sales", "purchases", "payroll", "opex", "capex", "cash_in", "cash_out")


class BudgetMonth(StrictInput):
    month: Month
    sales: Amount
    purchases: Amount
    payroll: Amount
    opex: Amount
    capex: Amount
    cash_in: Amount
    cash_out: Amount


class PlanInput(StrictInput):
    year: Annotated[int, Field(ge=2000, le=9998)]
    scenario: Annotated[str, Field(min_length=1, max_length=60), BeforeValidator(_text)]
    opening_cash: Amount
    months: list[BudgetMonth] = Field(min_length=12, max_length=12)

    @model_validator(mode="after")
    def year_is_complete(self) -> Self:
        if [m.month for m in self.months] != list(range(1, 13)):
            raise ValueError("Provide each month once in calendar order")
        return self


class SavePlan(PlanInput, Revision):
    derived_from_id: RowId | None = None


class Cutoff(StrictInput):
    through: Month

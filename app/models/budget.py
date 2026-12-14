"""An append-only annual plan. Each revision references its own company."""
from datetime import datetime

from sqlalchemy import (
    CheckConstraint, DateTime, ForeignKey, ForeignKeyConstraint, Identity,
    String, UniqueConstraint, func,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from app.core.database import Base


class BudgetPlan(Base):
    __tablename__ = "budget_plans"
    __table_args__ = (
        UniqueConstraint("company_id", "id"),
        UniqueConstraint("company_id", "request_key"),
        UniqueConstraint("company_id", "year", "scenario", "revision"),
        ForeignKeyConstraint(["company_id", "replaces_id"], ["budget_plans.company_id", "budget_plans.id"]),
        ForeignKeyConstraint(["company_id", "derived_from_id"], ["budget_plans.company_id", "budget_plans.id"]),
        CheckConstraint("year BETWEEN 2000 AND 9998", name="ck_budget_year"),
        CheckConstraint("scenario = btrim(scenario) AND length(scenario)>0", name="ck_budget_scenario"),
        CheckConstraint("revision>0", name="ck_budget_revision"),
        CheckConstraint("(revision=1 AND replaces_id IS NULL AND reason IS NULL) OR "
                        "(revision>1 AND replaces_id IS NOT NULL AND reason IS NOT NULL AND length(btrim(reason))>=3)",
                        name="ck_budget_reason"),
        CheckConstraint("request_hash ~ '^[0-9a-f]{64}$'", name="ck_budget_hash"),
        CheckConstraint('request_key COLLATE "C" ~ \'^[a-zA-Z0-9._:-]{8,100}$\'', name="ck_budget_key"),
        CheckConstraint("jsonb_typeof(payload)='object'", name="ck_budget_payload"),
    )
    id: Mapped[int] = mapped_column(Identity(always=True), primary_key=True)
    company_id: Mapped[int] = mapped_column(ForeignKey("companies.id"))
    actor_id: Mapped[int] = mapped_column(ForeignKey("users.id"))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    year: Mapped[int]
    scenario: Mapped[str] = mapped_column(String(60))
    revision: Mapped[int]
    replaces_id: Mapped[int | None]
    derived_from_id: Mapped[int | None]
    reason: Mapped[str | None] = mapped_column(String(240))
    request_key: Mapped[str] = mapped_column(String(100))
    request_hash: Mapped[str] = mapped_column(String(64))
    payload: Mapped[dict] = mapped_column(JSONB)

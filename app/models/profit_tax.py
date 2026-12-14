"""Immutable annual tax settings and internal calculation revisions."""
from datetime import date, datetime
from decimal import Decimal

from sqlalchemy import (
    CheckConstraint, DateTime, ForeignKey, ForeignKeyConstraint, Identity,
    Numeric, String, UniqueConstraint, func,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from app.core.database import Base


class ProfitTaxProfile(Base):
    __tablename__ = "profit_tax_profiles"
    __table_args__ = (
        UniqueConstraint("company_id", "tax_year", "revision"),
        UniqueConstraint("company_id", "tax_year", "id"),
        UniqueConstraint("company_id", "request_key"),
        CheckConstraint('tax_year = 2026', name="ck_profit_profile_tax_year"),
        CheckConstraint('revision > 0', name="ck_profit_profile_revision"),
        CheckConstraint('revision = 1 OR reason IS NOT NULL AND length(btrim(reason)) >= 3', name="ck_profit_profile_reason"),
        CheckConstraint('request_key COLLATE "C" ~ \'^[A-Za-z0-9._:-]{8,100}$\'', name="ck_profit_profile_request_key"),
        CheckConstraint("request_hash ~ '^[0-9a-f]{64}$'", name="ck_profit_profile_request_hash"),
        CheckConstraint("regime='standard_resident'", name="ck_profit_profile_regime"),
        CheckConstraint('prior_income >= 0 AND prior_income < 1e16', name="ck_profit_profile_prior_income"),
        CheckConstraint('length(btrim(source)) >= 3', name="ck_profit_profile_source"),
    )
    id: Mapped[int] = mapped_column(Identity(always=True), primary_key=True)
    company_id: Mapped[int] = mapped_column(ForeignKey("companies.id"))
    tax_year: Mapped[int]
    regime: Mapped[str] = mapped_column(String(32))
    prior_income: Mapped[Decimal] = mapped_column(Numeric(18, 2))
    source: Mapped[str] = mapped_column(String(240))
    revision: Mapped[int]
    reason: Mapped[str | None] = mapped_column(String(240))
    request_key: Mapped[str] = mapped_column(String(100))
    request_hash: Mapped[str] = mapped_column(String(64))
    actor_id: Mapped[int] = mapped_column(ForeignKey("users.id"))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class ProfitTaxDraft(Base):
    __tablename__ = "profit_tax_drafts"
    __table_args__ = (
        UniqueConstraint("company_id", "period_end", "revision"),
        UniqueConstraint("company_id", "request_key"),
        UniqueConstraint("company_id", "id"),
        ForeignKeyConstraint(["company_id", "tax_year", "profile_id"], [
            "profit_tax_profiles.company_id", "profit_tax_profiles.tax_year", "profit_tax_profiles.id",
        ]),
        CheckConstraint('tax_year = 2026', name="ck_profit_draft_tax_year"),
        CheckConstraint('revision > 0', name="ck_profit_draft_revision"),
        CheckConstraint('revision = 1 OR reason IS NOT NULL AND length(btrim(reason)) >= 3', name="ck_profit_draft_reason"),
        CheckConstraint('request_key COLLATE "C" ~ \'^[A-Za-z0-9._:-]{8,100}$\'', name="ck_profit_draft_request_key"),
        CheckConstraint("request_hash ~ '^[0-9a-f]{64}$'", name="ck_profit_draft_request_hash"),
        CheckConstraint("period_end IN ('2026-03-31','2026-06-30','2026-09-30','2026-12-31')", name="ck_profit_draft_period_end"),
        CheckConstraint("jsonb_typeof(payload)='object' AND payload->>'kind' IS NOT DISTINCT FROM 'internal'", name="ck_profit_draft_payload"),
        CheckConstraint("digest ~ '^[0-9a-f]{64}$'", name="ck_profit_draft_digest"),
    )
    id: Mapped[int] = mapped_column(Identity(always=True), primary_key=True)
    company_id: Mapped[int]
    tax_year: Mapped[int]
    profile_id: Mapped[int]
    period_end: Mapped[date]
    revision: Mapped[int]
    reason: Mapped[str | None] = mapped_column(String(240))
    request_key: Mapped[str] = mapped_column(String(100))
    request_hash: Mapped[str] = mapped_column(String(64))
    payload: Mapped[dict] = mapped_column(JSONB)
    digest: Mapped[str] = mapped_column(String(64))
    actor_id: Mapped[int] = mapped_column(ForeignKey("users.id"))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class ProfitTaxPosting(Base):
    """Immutable links to the journal. Corrections append a new row for a new revision."""
    __tablename__ = "profit_tax_postings"
    __table_args__ = (
        ForeignKeyConstraint(["company_id", "draft_id"],
                             ["profit_tax_drafts.company_id", "profit_tax_drafts.id"]),
        ForeignKeyConstraint(["company_id", "journal_id"],
                             ["journal_entries.company_id", "journal_entries.id"]),
        ForeignKeyConstraint(["company_id", "reversal_id"],
                             ["journal_entries.company_id", "journal_entries.id"]),
        UniqueConstraint("company_id", "request_key"),
        UniqueConstraint("draft_id"),
        UniqueConstraint("journal_id"),
        UniqueConstraint("reversal_id"),
        CheckConstraint("length(btrim(source)) >= 3", name="ck_profit_post_source"),
        CheckConstraint("request_hash ~ '^[0-9a-f]{64}$'", name="ck_profit_post_hash"),
        CheckConstraint('request_key COLLATE "C" ~ \'^[A-Za-z0-9._:-]{8,100}$\'', name="ck_profit_post_key"),
        CheckConstraint("journal_id IS NOT NULL OR reversal_id IS NOT NULL", name="ck_profit_post_effect"),
    )
    id: Mapped[int] = mapped_column(Identity(always=True), primary_key=True)
    company_id: Mapped[int]
    draft_id: Mapped[int]
    journal_id: Mapped[int | None]
    reversal_id: Mapped[int | None]
    actor_id: Mapped[int] = mapped_column(ForeignKey("users.id"))
    source: Mapped[str] = mapped_column(String(240))
    request_key: Mapped[str] = mapped_column(String(100))
    request_hash: Mapped[str] = mapped_column(String(64))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())

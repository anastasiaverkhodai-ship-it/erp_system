"""Append-only foreign currency register paired with posted UAH entries."""
from datetime import date, datetime

from sqlalchemy import (CheckConstraint, Identity, Date, DateTime, ForeignKey, ForeignKeyConstraint, Integer, String,
                        UniqueConstraint, func)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from app.core.database import Base


class FxCompanyFence(Base):
    """Private write conflict point for treasury and statement mutations in the same company."""
    __tablename__ = "fx_company_fences"
    company_id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=False)


class FxEvent(Base):
    __tablename__ = "fx_events"
    __table_args__ = (
        CheckConstraint('sequence_no>0', name="ck_fx_sequence"),
        CheckConstraint("code IN ('USD','EUR')", name="ck_fx_code"),
        CheckConstraint("kind IN ('receivable','payable','settle','buy','sell','revalue','reverse','match','opening')", name="ck_fx_kind"),
        CheckConstraint('request_key COLLATE "C" ~ \'^[A-Za-z0-9._:-]{8,100}$\'', name="ck_fx_key"),
        CheckConstraint("request_hash ~ '^[0-9a-f]{64}$'", name="ck_fx_hash"),
        CheckConstraint("(kind='reverse')=(reversal_of IS NOT NULL)", name="ck_fx_reversal"),
        CheckConstraint("(jsonb_typeof(payload->'lines')='array'\n              AND jsonb_typeof(payload->'moves')='array'\n              AND length(btrim(payload->>'reference')) BETWEEN 3 AND 120\n              AND payload#>>'{source,sha256}' ~ '^[0-9a-f]{64}$'\n              AND (payload#>>'{source,rate}')::numeric > 0) IS TRUE", name="ck_fx_payload"),
        ForeignKeyConstraint(["company_id", "statement_line_id"],
                             ["bank_statement_lines.company_id", "bank_statement_lines.id"]),
        ForeignKeyConstraint(["company_id", "matched_event_id"], ["fx_events.company_id", "fx_events.id"]),
        UniqueConstraint("company_id", "id"),
        UniqueConstraint("company_id", "sequence_no"),
        UniqueConstraint("company_id", "request_key"),
        UniqueConstraint("company_id", "journal_id"),
        UniqueConstraint("company_id", "reversal_of"),
        ForeignKeyConstraint(["company_id", "journal_id"], ["journal_entries.company_id", "journal_entries.id"]),
        ForeignKeyConstraint(["company_id", "reversal_of"], ["fx_events.company_id", "fx_events.id"]),
    )

    id: Mapped[int] = mapped_column(Identity(always=True), primary_key=True)
    company_id: Mapped[int] = mapped_column(ForeignKey("companies.id"))
    sequence_no: Mapped[int] = mapped_column(Integer)
    actor_id: Mapped[int] = mapped_column(ForeignKey("users.id"))
    day: Mapped[date] = mapped_column(Date)
    code: Mapped[str] = mapped_column(String(3))
    kind: Mapped[str] = mapped_column(String(12))
    request_key: Mapped[str] = mapped_column(String(100))
    request_hash: Mapped[str] = mapped_column(String(64))
    journal_id: Mapped[int | None] = mapped_column(Integer)
    opening_line_id: Mapped[int | None] = mapped_column(ForeignKey("journal_entry_lines.id"))
    statement_line_id: Mapped[int | None] = mapped_column(Integer)
    matched_event_id: Mapped[int | None] = mapped_column(Integer)
    reversal_of: Mapped[int | None] = mapped_column(Integer)
    payload: Mapped[dict] = mapped_column(JSONB)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())

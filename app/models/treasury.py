"""An immutable event stream per company, referencing existing ERP payments."""
from datetime import datetime

from sqlalchemy import (CheckConstraint, DateTime, ForeignKey, ForeignKeyConstraint, Index,
                        Identity, String, UniqueConstraint, func)
from sqlalchemy.orm import Mapped, mapped_column

from app.core.database import Base


class TreasuryEvent(Base):
    __tablename__ = "treasury_events"
    __table_args__ = (
        Index("ix_treasury_payment", "company_id", "payment_id", "sequence_no"),
        ForeignKeyConstraint(["company_id", "source_account_id"], ["accounts.company_id", "accounts.id"]),
        UniqueConstraint("company_id", "sequence_no"),
        UniqueConstraint("company_id", "request_key"),
        UniqueConstraint("company_id", "reconciliation_id"),
        ForeignKeyConstraint(["company_id", "payment_id"], ["payments.company_id", "payments.id"]),
        ForeignKeyConstraint(["company_id", "reconciliation_id"],
                             ["bank_statement_reconciliations.company_id", "bank_statement_reconciliations.id"]),
        CheckConstraint("sequence_no>0", name="ck_treasury_sequence"),
        CheckConstraint("action IN ('expect','submit','approve','reject','withdraw','confirm','reconcile')",
                        name="ck_treasury_action"),
        CheckConstraint("(action='reconcile') = (reconciliation_id IS NOT NULL)", name="ck_treasury_match"),
        CheckConstraint("(action IN ('reject','withdraw') AND reason IS NOT NULL AND length(btrim(reason))>=3)"
                        " OR (action NOT IN ('reject','withdraw') AND reason IS NULL)", name="ck_treasury_reason"),
        CheckConstraint("request_hash ~ '^[0-9a-f]{64}$'", name="ck_treasury_hash"),
        CheckConstraint('request_key COLLATE "C" ~ \'^[a-zA-Z0-9._:-]{8,100}$\'', name="ck_treasury_key"),
    )
    id: Mapped[int] = mapped_column(Identity(always=True), primary_key=True)
    company_id: Mapped[int] = mapped_column(ForeignKey("companies.id"))
    sequence_no: Mapped[int]
    payment_id: Mapped[int]
    reconciliation_id: Mapped[int | None]
    source_account_id: Mapped[int | None]
    action: Mapped[str] = mapped_column(String(12))
    reason: Mapped[str | None] = mapped_column(String(240))
    actor_id: Mapped[int] = mapped_column(ForeignKey("users.id"))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    request_key: Mapped[str] = mapped_column(String(100))
    request_hash: Mapped[str] = mapped_column(String(64))

"""An approval is a decision about a specific revision of a real company record."""
from datetime import datetime
from decimal import Decimal

from sqlalchemy import (Boolean, CheckConstraint, DateTime, Identity, Index, Integer,
                        Numeric, String, UniqueConstraint, func)
from sqlalchemy.orm import Mapped, mapped_column

from app.core.database import Base


class ControlFence(Base):
    __tablename__ = "control_fences"
    company_id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=False)


class ControlEvent(Base):
    __tablename__ = "control_events"
    __table_args__ = (
        UniqueConstraint("company_id", "request_key"),
        Index("ix_control_target", "company_id", "kind", "target_id", "id"),
        CheckConstraint("kind IN ('policy','trade','warehouse','payment','period')", name="ck_control_kind"),
        CheckConstraint("action IN ('propose','submit','approve','allow','reject','withdraw')", name="ck_control_action"),
        CheckConstraint("char_length(btrim(reason)) BETWEEN 3 AND 240", name="ck_control_reason"),
        CheckConstraint("request_hash ~ '^[0-9a-f]{64}$' AND source_hash ~ '^[0-9a-f]{64}$'", name="ck_control_hash"),
        CheckConstraint('request_key COLLATE "C" ~ \'^[a-zA-Z0-9._:-]{8,100}$\'', name="ck_control_key"),
        CheckConstraint("limit_amount > 0 AND limit_amount <= 99999999999999.99", name="ck_control_limit"),
    )
    id: Mapped[int] = mapped_column(Identity(always=True), primary_key=True)
    company_id: Mapped[int] = mapped_column(Integer)
    kind: Mapped[str] = mapped_column(String(12))
    target_id: Mapped[int] = mapped_column(Integer)
    action: Mapped[str] = mapped_column(String(12))
    actor_id: Mapped[int] = mapped_column(Integer)
    prev_id: Mapped[int | None] = mapped_column(Integer)
    policy_id: Mapped[int | None] = mapped_column(Integer)
    submitter_id: Mapped[int] = mapped_column(Integer)
    rule_id: Mapped[int | None] = mapped_column(Integer)
    reviewer_id: Mapped[int | None] = mapped_column(Integer)
    amount: Mapped[Decimal | None] = mapped_column(Numeric(38, 2))
    currency: Mapped[str] = mapped_column(String(3))
    limit_amount: Mapped[Decimal] = mapped_column(Numeric(16, 2))
    needs_exception: Mapped[bool] = mapped_column(Boolean)
    source_hash: Mapped[str] = mapped_column(String(64))
    reason: Mapped[str] = mapped_column(String(240))
    request_key: Mapped[str] = mapped_column(String(100))
    request_hash: Mapped[str] = mapped_column(String(64))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())

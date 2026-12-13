"""Product review history is independent of every company and its documents."""

from datetime import datetime

from sqlalchemy import (
    CheckConstraint,
    DateTime,
    ForeignKey,
    ForeignKeyConstraint,
    Identity,
    Integer,
    String,
    UniqueConstraint,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from app.core.database import Base


class PayrollProductReviewEvent(Base):
    __tablename__ = "payroll_product_review_events"

    id: Mapped[int] = mapped_column(Integer, Identity(always=True), primary_key=True)
    actor_id: Mapped[int] = mapped_column(
        ForeignKey("users.id", ondelete="RESTRICT"), nullable=False,
    )
    request_key: Mapped[str] = mapped_column(String(120), nullable=False)
    request_fingerprint: Mapped[str] = mapped_column(String(64), nullable=False)
    kind: Mapped[str] = mapped_column(String(16), nullable=False)
    mode: Mapped[str] = mapped_column(String(32), nullable=False)
    policy_id: Mapped[int | None] = mapped_column(Integer)
    payload: Mapped[dict] = mapped_column(JSONB, nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=text("clock_timestamp()"),
    )

    __table_args__ = (
        UniqueConstraint("request_key", name="uq_product_review_request"),
        ForeignKeyConstraint(
            ["policy_id"],
            ["payroll_product_review_events.id"],
            name="fk_product_review_policy",
            ondelete="RESTRICT",
        ),
        CheckConstraint(
            "kind IN ('policy', 'oral', 'written') "
            "AND mode IN ('written_only', 'oral_or_written') "
            "AND (kind <> 'policy' OR policy_id IS NULL) "
            "AND (kind <> 'oral' OR mode = 'oral_or_written')",
            name="ck_product_review_mode",
        ),
        CheckConstraint(
            "length(btrim(request_key)) > 0 AND request_key = btrim(request_key) "
            "AND request_fingerprint ~ '^[0-9a-f]{64}$'",
            name="ck_product_review_request",
        ),
        CheckConstraint("jsonb_typeof(payload) = 'object'", name="ck_product_review_object"),
    )


class PayrollReviewProfileChange(Base):
    """Authenticated profile grants and revocations in one scope."""

    __tablename__ = "payroll_review_profile_changes"

    id: Mapped[int] = mapped_column(Integer, Identity(always=True), primary_key=True)
    company_id: Mapped[int | None] = mapped_column(ForeignKey("companies.id", ondelete="RESTRICT"))
    actor_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="RESTRICT"), nullable=False)
    target_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="RESTRICT"), nullable=False)
    before_profiles: Mapped[list[str]] = mapped_column(JSONB, nullable=False)
    after_profiles: Mapped[list[str]] = mapped_column(JSONB, nullable=False)
    reason: Mapped[str] = mapped_column(String(500), nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=text("clock_timestamp()"),
    )

    __table_args__ = (
        CheckConstraint("actor_id <> target_id", name="ck_review_profile_change_actor"),
        CheckConstraint(
            "length(regexp_replace(reason, '^\\s+|\\s+$', '', 'g')) BETWEEN 3 AND 500",
            name="ck_review_profile_change_reason",
        ),
        CheckConstraint(
            "jsonb_typeof(before_profiles) = 'array' AND jsonb_typeof(after_profiles) = 'array' "
            "AND NOT (before_profiles @> after_profiles AND after_profiles @> before_profiles)",
            name="ck_review_profile_change_sets",
        ),
    )

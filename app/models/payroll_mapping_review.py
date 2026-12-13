"""Company-scoped history of independent mapping reviews and acceptance modes."""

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


class PayrollMappingReviewEvent(Base):
    __tablename__ = "payroll_mapping_review_events"

    id: Mapped[int] = mapped_column(Integer, Identity(always=True), primary_key=True)
    company_id: Mapped[int] = mapped_column(
        ForeignKey("companies.id", ondelete="RESTRICT"), nullable=False,
    )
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
        UniqueConstraint("company_id", "id", name="uq_mapping_review_company"),
        UniqueConstraint("company_id", "request_key", name="uq_mapping_review_request"),
        ForeignKeyConstraint(
            ["company_id", "policy_id"],
            ["payroll_mapping_review_events.company_id", "payroll_mapping_review_events.id"],
            name="fk_mapping_review_policy",
            ondelete="RESTRICT",
        ),
        CheckConstraint(
            "kind IN ('policy', 'oral', 'written') "
            "AND mode IN ('written_only', 'oral_or_written') "
            "AND (kind <> 'policy' OR policy_id IS NULL) "
            "AND (kind <> 'oral' OR (mode = 'oral_or_written' AND policy_id IS NOT NULL))",
            name="ck_mapping_review_mode",
        ),
        CheckConstraint(
            "length(btrim(request_key)) > 0 AND request_key = btrim(request_key) "
            "AND request_fingerprint ~ '^[0-9a-f]{64}$'",
            name="ck_mapping_review_request",
        ),
        CheckConstraint("jsonb_typeof(payload) = 'object'", name="ck_mapping_review_object"),
    )

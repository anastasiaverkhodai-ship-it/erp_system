"""Committed changes. No foreign keys to mutable or deletable business rows."""
from datetime import datetime

from sqlalchemy import BigInteger, CheckConstraint, DateTime, Identity, Index, Integer, String, Text, func
from sqlalchemy.dialects.postgresql import ARRAY
from sqlalchemy.orm import Mapped, mapped_column

from app.core.database import Base


class ControlAudit(Base):
    __tablename__ = "control_audit"
    __table_args__ = (
        CheckConstraint("operation IN ('INSERT','UPDATE','DELETE','TRUNCATE','VIEW','EXPORT','DENIED')", name="ck_control_audit_operation"),
        Index("ix_control_audit_company_cursor", "company_id", "id"),
        Index("ix_control_audit_entity_cursor", "company_id", "entity", "id"),
        Index("ix_control_audit_actor_cursor", "company_id", "actor_id", "id"),
    )

    id: Mapped[int] = mapped_column(BigInteger, Identity(always=True), primary_key=True)
    company_id: Mapped[int | None] = mapped_column(Integer)
    actor_id: Mapped[int | None] = mapped_column(Integer)
    entity: Mapped[str] = mapped_column(String(255))
    entity_id: Mapped[str | None] = mapped_column(Text)
    operation: Mapped[str] = mapped_column(String(8))
    changed: Mapped[list[str]] = mapped_column(ARRAY(Text))
    previous_hash: Mapped[str | None] = mapped_column(String(64))
    current_hash: Mapped[str | None] = mapped_column(String(64))
    transaction_id: Mapped[int] = mapped_column(BigInteger, server_default=func.txid_current())
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.statement_timestamp())

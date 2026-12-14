"""Immutable bytes and an append-only delivery journal. No connection secrets."""
from datetime import datetime
from sqlalchemy import (CheckConstraint, DateTime, ForeignKeyConstraint, Identity, Index, Integer,
                        LargeBinary, String, UniqueConstraint, func, text)
from sqlalchemy.orm import Mapped, mapped_column

from app.core.database import Base


class ExchangeFile(Base):
    __tablename__ = "exchange_files"
    __table_args__ = (
        UniqueConstraint("company_id", "id"),
        UniqueConstraint("company_id", "request_key"),
        UniqueConstraint("company_id", "receipt_ref"),
        CheckConstraint("(kind='receipt')=(receipt_ref IS NOT NULL)", name="ck_exchange_receipt"),
        CheckConstraint("flow IN ('import','export')", name="ck_exchange_flow"),
        CheckConstraint("kind IN ('bank_statement','payment','counterparty','trade','edi','tax','receipt')",
                        name="ck_exchange_kind"),
        CheckConstraint("size BETWEEN 1 AND 655360 AND size=octet_length(content) AND "
                        "sha256=encode(sha256(content),'hex')", name="ck_exchange_content"),
        Index("ux_exchange_import", "company_id", "kind", "sha256", unique=True,
              postgresql_where=text("flow='import'")),
    )
    id: Mapped[int] = mapped_column(Identity(always=True), primary_key=True)
    company_id: Mapped[int] = mapped_column(Integer)
    actor_id: Mapped[int] = mapped_column(Integer)
    kind: Mapped[str] = mapped_column(String(24))
    flow: Mapped[str] = mapped_column(String(8))
    target_id: Mapped[int | None] = mapped_column(Integer)
    receipt_ref: Mapped[str | None] = mapped_column(String(64))
    filename: Mapped[str] = mapped_column(String(120))
    size: Mapped[int] = mapped_column(Integer)
    content: Mapped[bytes] = mapped_column(LargeBinary, deferred=True)
    sha256: Mapped[str] = mapped_column(String(64))
    request_key: Mapped[str] = mapped_column(String(100))
    request_hash: Mapped[str] = mapped_column(String(64))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class ExchangeEvent(Base):
    __tablename__ = "exchange_events"
    __table_args__ = (
        ForeignKeyConstraint(["company_id", "file_id"], ["exchange_files.company_id", "exchange_files.id"]),
        UniqueConstraint("company_id", "request_key"),
        UniqueConstraint("previous_id"),
        Index("ix_exchange_thread", "company_id", "file_id", "channel", "id"),
        Index("ux_exchange_channel", "company_id", "file_id", "channel", unique=True,
              postgresql_where=text("previous_id IS NULL AND channel IS NOT NULL")),
        CheckConstraint("action IN ('verified','pending','processing','sent','failed','unknown','exhausted')",
                        name="ck_exchange_action"),
        CheckConstraint("attempts BETWEEN 0 AND 4", name="ck_exchange_attempts"),
        CheckConstraint("channel IS NULL OR channel IN ('api','webhook','email')", name="ck_exchange_channel"),
    )
    id: Mapped[int] = mapped_column(Identity(always=True), primary_key=True)
    company_id: Mapped[int] = mapped_column(Integer)
    file_id: Mapped[int] = mapped_column(Integer)
    actor_id: Mapped[int | None] = mapped_column(Integer)
    action: Mapped[str] = mapped_column(String(16))
    previous_id: Mapped[int | None] = mapped_column(Integer)
    channel: Mapped[str | None] = mapped_column(String(10))
    attempts: Mapped[int] = mapped_column(Integer)
    next_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    error: Mapped[str | None] = mapped_column(String(40))
    destination_hash: Mapped[str] = mapped_column(String(64))
    key_id: Mapped[str | None] = mapped_column(String(60))
    signature: Mapped[bytes | None] = mapped_column(LargeBinary)
    request_key: Mapped[str | None] = mapped_column(String(100))
    request_hash: Mapped[str | None] = mapped_column(String(64))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())

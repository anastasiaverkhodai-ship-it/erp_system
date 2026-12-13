"""Private, append-only D1/D5/D6 draft evidence. Never a filing."""

from datetime import datetime

import sqlalchemy as sa
from sqlalchemy.orm import Mapped, mapped_column

from app.core.database import Base


class PayrollAnnexArchive(Base):
    __tablename__ = "payroll_annex_archives"

    id: Mapped[int] = mapped_column(sa.Integer, sa.Identity(always=True), primary_key=True)
    company_id: Mapped[int] = mapped_column(sa.Integer, nullable=False)
    report_id: Mapped[int] = mapped_column(sa.Integer, nullable=False)
    actor_id: Mapped[int] = mapped_column(sa.ForeignKey("users.id", ondelete="RESTRICT"), nullable=False)
    request_key: Mapped[str] = mapped_column(sa.String(120), nullable=False)
    request_sha256: Mapped[str] = mapped_column(sa.String(64), nullable=False)
    archive_sha256: Mapped[str] = mapped_column(sa.String(64), nullable=False)
    xml_sha256: Mapped[str] = mapped_column(sa.String(64), nullable=False)
    content: Mapped[bytes] = mapped_column(sa.LargeBinary, nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        sa.DateTime(timezone=True), nullable=False, server_default=sa.text("clock_timestamp()"),
    )

    __table_args__ = (
        sa.ForeignKeyConstraint(
            ["company_id", "report_id"],
            ["payroll_regulatory_reports.company_id", "payroll_regulatory_reports.id"],
            name="fk_annex_archive_report", ondelete="RESTRICT",
        ),
        sa.UniqueConstraint("company_id", "request_key", name="uq_annex_archive_request"),
        sa.UniqueConstraint("company_id", "report_id", name="uq_annex_archive_report"),
        sa.CheckConstraint(
            "request_key COLLATE \"C\" ~ '^[A-Za-z0-9_.:-]{8,120}$'", name="ck_annex_archive_request",
        ),
        sa.CheckConstraint(
            "request_sha256 ~ '^[0-9a-f]{64}$' AND archive_sha256 ~ '^[0-9a-f]{64}$' "
            "AND xml_sha256 ~ '^[0-9a-f]{64}$'", name="ck_annex_archive_hashes",
        ),
        sa.CheckConstraint("octet_length(content) BETWEEN 1 AND 33554432", name="ck_annex_archive_size"),
    )

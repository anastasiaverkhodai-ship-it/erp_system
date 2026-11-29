"""Migration-aligned metadata for internal aggregate snapshots."""
from datetime import datetime
from sqlalchemy import BigInteger, CHAR, CheckConstraint, DateTime, Identity, Integer, String, UniqueConstraint, text
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column
from app.core.database import Base


class PayrollRegulatoryAggregateSnapshot(Base):
    __tablename__ = 'payroll_regulatory_aggregate_snapshots'
    __table_args__ = (
        CheckConstraint('company_id > 0 AND payroll_period_id > 0', name='ck_pras_scope'),
        CheckConstraint("report_kind IN ('d1', '4df')", name='ck_pras_report'),
        CheckConstraint("scope_sha256 ~ '^[0-9a-f]{64}$' AND projection_sha256 ~ '^[0-9a-f]{64}$'", name='ck_pras_hashes'),
        CheckConstraint("(projection->>'official_generation' = 'BLOCKED' AND projection->'official_form_fields_verified' = 'false'::jsonb AND projection->'approved_mappings' = '0'::jsonb AND jsonb_typeof(projection->'members') = 'array' AND jsonb_array_length(projection->'members') >= 2) IS TRUE", name='ck_pras_blocked'),
        UniqueConstraint('company_id', 'payroll_period_id', 'report_kind', 'scope_sha256', name='uq_pras_scope'),
    )
    id: Mapped[int] = mapped_column(BigInteger, Identity(always=False), primary_key=True)
    company_id: Mapped[int] = mapped_column(Integer, nullable=False)
    payroll_period_id: Mapped[int] = mapped_column(Integer, nullable=False)
    report_kind: Mapped[str] = mapped_column(String(10), nullable=False)
    scope_sha256: Mapped[str] = mapped_column(CHAR(64), nullable=False)
    schema_version: Mapped[str] = mapped_column(String(64), nullable=False)
    projection: Mapped[dict] = mapped_column(JSONB, nullable=False)
    projection_sha256: Mapped[str] = mapped_column(CHAR(64), nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=text('now()'))

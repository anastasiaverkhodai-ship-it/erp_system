"""Company-owned management centres and immutable versions of internal reports."""
from datetime import date, datetime

from sqlalchemy import (
    Boolean, CheckConstraint, DateTime, ForeignKey, ForeignKeyConstraint, Identity,
    String, UniqueConstraint, func,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from app.core.database import Base


class _Revision:
    id: Mapped[int] = mapped_column(Identity(always=True), primary_key=True)
    company_id: Mapped[int] = mapped_column(ForeignKey("companies.id"))
    revision: Mapped[int]
    reason: Mapped[str | None] = mapped_column(String(240))
    request_key: Mapped[str] = mapped_column(String(100))
    request_hash: Mapped[str] = mapped_column(String(64))
    actor_id: Mapped[int] = mapped_column(ForeignKey("users.id"))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class ManagementCenter(_Revision, Base):
    __tablename__ = "management_centers"
    __table_args__ = (
        UniqueConstraint("company_id", "code", "revision"),
        UniqueConstraint("company_id", "request_key"),
        ForeignKeyConstraint(["company_id", "department_id"], ["departments.company_id", "departments.id"]),
        CheckConstraint("kind IN ('cost','profit')", name="ck_mgmt_center_kind"),
        CheckConstraint("length(btrim(name)) > 0", name="ck_mgmt_center_name"),
        CheckConstraint("revision > 0", name="ck_mgmt_center_revision"),
        CheckConstraint('code = btrim(code) AND length(code)>0', name="ck_mgmt_center_code"),
        CheckConstraint('(revision=1 AND reason IS NULL) OR (revision>1 AND reason IS NOT NULL AND length(btrim(reason))>=3)', name="ck_mgmt_center_reason"),
        CheckConstraint("request_hash ~ '^[0-9a-f]{64}$'", name="ck_mgmt_center_request_hash"),
        CheckConstraint('request_key COLLATE "C" ~ \'^[a-zA-Z0-9._:-]{8,100}$\'', name="ck_mgmt_center_request_key"),
    )
    code: Mapped[str] = mapped_column(String(32))
    name: Mapped[str] = mapped_column(String(160))
    kind: Mapped[str] = mapped_column(String(8))
    department_id: Mapped[int | None]
    active: Mapped[bool]


class ManagementReport(_Revision, Base):
    __tablename__ = "management_reports"
    __table_args__ = (
        UniqueConstraint("company_id", "period_start", "period_end", "revision"),
        UniqueConstraint("company_id", "request_key"),
        CheckConstraint("period_start <= period_end", name="ck_mgmt_report_period"),
        CheckConstraint("revision > 0", name="ck_mgmt_report_revision"),
        CheckConstraint("jsonb_typeof(payload)='object'", name="ck_mgmt_report_payload"),
        CheckConstraint('(revision=1 AND reason IS NULL) OR (revision>1 AND reason IS NOT NULL AND length(btrim(reason))>=3)', name="ck_mgmt_report_reason"),
        CheckConstraint("request_hash ~ '^[0-9a-f]{64}$'", name="ck_mgmt_report_request_hash"),
        CheckConstraint('request_key COLLATE "C" ~ \'^[a-zA-Z0-9._:-]{8,100}$\'', name="ck_mgmt_report_request_key"),
        CheckConstraint("digest ~ '^[0-9a-f]{64}$'", name="ck_mgmt_report_digest"),
    )
    period_start: Mapped[date]
    period_end: Mapped[date]
    include_departments: Mapped[bool] = mapped_column(Boolean)
    payload: Mapped[dict] = mapped_column(JSONB)
    digest: Mapped[str] = mapped_column(String(64))

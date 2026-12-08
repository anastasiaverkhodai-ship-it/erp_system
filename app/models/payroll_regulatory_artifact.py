"""Append-only retained INTERNAL XML, separate from generated declarations."""
from datetime import datetime
from sqlalchemy import (Integer, String, LargeBinary, DateTime, CheckConstraint, ForeignKey,
                        ForeignKeyConstraint, UniqueConstraint, func)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column
from app.core.database import Base


class PayrollRegulatoryArtifact(Base):
    __tablename__ = 'payroll_regulatory_artifacts'
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    company_id: Mapped[int] = mapped_column(Integer, nullable=False)
    payroll_period_id: Mapped[int] = mapped_column(Integer, nullable=False)
    report_id: Mapped[int] = mapped_column(Integer, nullable=False)
    report_kind: Mapped[str] = mapped_column(String(16), nullable=False)
    version: Mapped[int] = mapped_column(Integer, nullable=False)
    document_type: Mapped[str] = mapped_column(String(16), nullable=False)
    previous_artifact_id: Mapped[int | None] = mapped_column(Integer)
    previous_sha256: Mapped[str | None] = mapped_column(String(64))
    request_key: Mapped[str] = mapped_column(String(120), nullable=False)
    request: Mapped[dict] = mapped_column(JSONB, nullable=False)
    request_sha256: Mapped[str] = mapped_column(String(64), nullable=False)
    source_snapshot: Mapped[dict] = mapped_column(JSONB, nullable=False)
    source_sha256: Mapped[str] = mapped_column(String(64), nullable=False)
    manifest: Mapped[dict] = mapped_column(JSONB, nullable=False)
    artifact_sha256: Mapped[str] = mapped_column(String(64), nullable=False)
    xml_bytes: Mapped[bytes] = mapped_column(LargeBinary, nullable=False)
    xml_sha256: Mapped[str] = mapped_column(String(64), nullable=False)
    status: Mapped[str] = mapped_column(String(32), nullable=False, default='internal_review_only', server_default='internal_review_only')
    created_by: Mapped[int] = mapped_column(ForeignKey('users.id', ondelete='RESTRICT'), nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())
    __table_args__ = (
        UniqueConstraint('company_id','id',name='uq_regxml_company_id'),
        UniqueConstraint('company_id','payroll_period_id','report_kind','version',name='uq_regxml_version'),
        UniqueConstraint('company_id','payroll_period_id','report_kind','request_key',name='uq_regxml_request'),
        UniqueConstraint('company_id','report_id',name='uq_regxml_report'),
        ForeignKeyConstraint(['company_id','payroll_period_id'],['payroll_periods.company_id','payroll_periods.id'],name='fk_regxml_period',ondelete='RESTRICT'),
        ForeignKeyConstraint(['company_id','report_id'],['payroll_regulatory_reports.company_id','payroll_regulatory_reports.id'],name='fk_regxml_report',ondelete='RESTRICT'),
        ForeignKeyConstraint(['company_id','previous_artifact_id'],['payroll_regulatory_artifacts.company_id','payroll_regulatory_artifacts.id'],name='fk_regxml_previous',ondelete='RESTRICT'),
        CheckConstraint("report_kind = '4df'",name='ck_regxml_form'),
        CheckConstraint("status = 'internal_review_only'",name='ck_regxml_internal'),
        CheckConstraint("document_type IN ('original','new','correction')",name='ck_regxml_type'),
        CheckConstraint("length(request_key) BETWEEN 8 AND 120 AND version > 0",name='ck_regxml_version_request'),
        CheckConstraint("octet_length(xml_bytes) BETWEEN 1 AND 20971520",name='ck_regxml_size'),
        CheckConstraint("request_sha256 ~ '^[0-9a-f]{64}$' AND source_sha256 ~ '^[0-9a-f]{64}$' AND artifact_sha256 ~ '^[0-9a-f]{64}$' AND xml_sha256 ~ '^[0-9a-f]{64}$'",name='ck_regxml_hashes'),
        CheckConstraint("(version=1 AND document_type='original' AND previous_artifact_id IS NULL AND previous_sha256 IS NULL) OR (version>1 AND document_type IN ('new','correction') AND previous_artifact_id IS NOT NULL AND previous_sha256 ~ '^[0-9a-f]{64}$')",name='ck_regxml_chain'),
    )

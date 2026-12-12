"""Append-only private documentary facts, separately independently reviewed."""
from datetime import date, datetime
from sqlalchemy import (CheckConstraint, Date, DateTime, ForeignKeyConstraint, Index,
    Integer, LargeBinary, String, UniqueConstraint, func)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column
from app.core.database import Base


class PayrollPersonnelReportingFact(Base):
    __tablename__ = 'payroll_personnel_reporting_facts'
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    company_id: Mapped[int] = mapped_column(Integer, nullable=False)
    employee_id: Mapped[int] = mapped_column(Integer, nullable=False)
    employment_contract_id: Mapped[int | None] = mapped_column(Integer)
    employment_event_id: Mapped[int | None] = mapped_column(Integer)
    fact_kind: Mapped[str] = mapped_column(String(32), nullable=False)
    valid_from: Mapped[date] = mapped_column(Date, nullable=False)
    valid_to: Mapped[date] = mapped_column(Date, nullable=False)
    supersedes_id: Mapped[int | None] = mapped_column(Integer)
    revision: Mapped[int] = mapped_column(Integer, nullable=False)
    request_key: Mapped[str] = mapped_column(String(120), nullable=False)
    payload: Mapped[dict] = mapped_column(JSONB, nullable=False)
    fingerprint: Mapped[str] = mapped_column(String(64), nullable=False)
    source_snapshot: Mapped[dict] = mapped_column(JSONB, nullable=False)
    source_sha256: Mapped[str] = mapped_column(String(64), nullable=False)
    document_content: Mapped[bytes | None] = mapped_column(LargeBinary)
    document_sha256: Mapped[str | None] = mapped_column(String(64))
    document_size: Mapped[int] = mapped_column(Integer, nullable=False)
    created_by: Mapped[int] = mapped_column(Integer, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())
    __table_args__ = (
        UniqueConstraint('company_id','id',name='uq_personnel_fact_company'),
        UniqueConstraint('company_id','request_key',name='uq_personnel_fact_request'),
        ForeignKeyConstraint(['company_id','employee_id'],['employees.company_id','employees.id'],name='fk_personnel_fact_employee',ondelete='RESTRICT'),
        ForeignKeyConstraint(['company_id','employment_contract_id'],['employment_contracts.company_id','employment_contracts.id'],name='fk_personnel_fact_contract',ondelete='RESTRICT'),
        ForeignKeyConstraint(['company_id','employment_event_id'],['employment_events.company_id','employment_events.id'],name='fk_personnel_fact_event',ondelete='RESTRICT'),
        ForeignKeyConstraint(['company_id','supersedes_id'],['payroll_personnel_reporting_facts.company_id','payroll_personnel_reporting_facts.id'],name='fk_personnel_fact_parent',ondelete='RESTRICT'),
        ForeignKeyConstraint(['created_by'],['users.id'],name='fk_personnel_fact_creator',ondelete='RESTRICT'),
        CheckConstraint("fact_kind IN ('citizenship','gender','nonfixed_work_time','new_workplace')",name='ck_personnel_fact_kind'),
        CheckConstraint('valid_to>=valid_from',name='ck_personnel_fact_dates'),
        CheckConstraint('(supersedes_id IS NULL AND revision=1) OR (supersedes_id IS NOT NULL AND revision>1)',name='ck_personnel_fact_revision'),
        CheckConstraint("jsonb_typeof(payload)='object' AND jsonb_typeof(source_snapshot)='object'",name='ck_personnel_fact_payload'),
        CheckConstraint("fingerprint ~ '^[0-9a-f]{64}$' AND source_sha256 ~ '^[0-9a-f]{64}$'",name='ck_personnel_fact_hash'),
        CheckConstraint("(document_content IS NULL AND document_sha256 IS NULL AND document_size=0) OR (document_content IS NOT NULL AND document_sha256 ~ '^[0-9a-f]{64}$' AND document_size=octet_length(document_content) AND document_size BETWEEN 1 AND 2097152)",name='ck_personnel_fact_document'),
        Index('ix_personnel_fact_scope','company_id','employee_id','fact_kind','valid_from','valid_to'),
    )


class PayrollPersonnelReportingFactReview(Base):
    __tablename__ = 'payroll_personnel_reporting_fact_reviews'
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    company_id: Mapped[int] = mapped_column(Integer, nullable=False)
    fact_id: Mapped[int] = mapped_column(Integer, nullable=False)
    decision: Mapped[str] = mapped_column(String(12), nullable=False)
    reviewed_by: Mapped[int] = mapped_column(Integer, nullable=False)
    review_reference: Mapped[str] = mapped_column(String(1000), nullable=False)
    reviewed_fingerprint: Mapped[str] = mapped_column(String(64), nullable=False)
    reviewed_source_sha256: Mapped[str] = mapped_column(String(64), nullable=False)
    reviewed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())
    __table_args__ = (
        UniqueConstraint('company_id','id',name='uq_personnel_fact_review_company'),
        UniqueConstraint('company_id','fact_id',name='uq_personnel_fact_review_request'),
        ForeignKeyConstraint(['company_id','fact_id'],['payroll_personnel_reporting_facts.company_id','payroll_personnel_reporting_facts.id'],name='fk_personnel_fact_review_request',ondelete='RESTRICT'),
        ForeignKeyConstraint(['reviewed_by'],['users.id'],name='fk_personnel_fact_reviewer',ondelete='RESTRICT'),
        CheckConstraint("decision IN ('approved','rejected') AND length(trim(review_reference))>=10",name='ck_personnel_fact_review_decision'),
        CheckConstraint("reviewed_fingerprint ~ '^[0-9a-f]{64}$' AND reviewed_source_sha256 ~ '^[0-9a-f]{64}$'",name='ck_personnel_fact_review_hash'),
    )

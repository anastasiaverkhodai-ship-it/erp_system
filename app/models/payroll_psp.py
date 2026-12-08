"""Native documentary PSP claims and immutable monthly decisions.

No registration/migration is performed by this file. The additive migration
must install append-only, independent-review and complete-binding SQL guards.
"""
from datetime import date, datetime
from sqlalchemy import (BigInteger, CheckConstraint, Date, DateTime, ForeignKey, ForeignKeyConstraint,
                        Integer, LargeBinary, String, UniqueConstraint, func, text)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column
from app.core.database import Base


class PayrollPSPDocument(Base):
    __tablename__ = 'payroll_psp_documents'
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    company_id: Mapped[int] = mapped_column(ForeignKey('companies.id'), nullable=False)
    employee_id: Mapped[int] = mapped_column(Integer, nullable=False)
    document_kind: Mapped[str] = mapped_column(String(80), nullable=False)
    subject_key: Mapped[str] = mapped_column(String(100), nullable=False)
    issued_on: Mapped[date] = mapped_column(Date, nullable=False)
    received_on: Mapped[date] = mapped_column(Date, nullable=False)
    valid_from: Mapped[date | None] = mapped_column(Date)
    valid_to: Mapped[date | None] = mapped_column(Date)
    valid_to_reason: Mapped[str | None] = mapped_column(String(32))
    document_number: Mapped[str | None] = mapped_column(String(150))
    internal_registration_id: Mapped[str] = mapped_column(String(150), nullable=False)
    source_kind: Mapped[str] = mapped_column(String(32), nullable=False)
    archive_reference: Mapped[str | None] = mapped_column(String(1000))
    content_bytes: Mapped[bytes | None] = mapped_column(LargeBinary)
    content_sha256: Mapped[str | None] = mapped_column(String(64))
    content_size: Mapped[int | None] = mapped_column(Integer)
    content_media_type: Mapped[str | None] = mapped_column(String(100))
    existing_tax_evidence_id: Mapped[int | None] = mapped_column(Integer)
    source_evidence_snapshot: Mapped[dict | None] = mapped_column(JSONB(none_as_null=True))
    request_key: Mapped[str] = mapped_column(String(120), nullable=False)
    fingerprint: Mapped[str] = mapped_column(String(64), nullable=False)
    created_by: Mapped[int] = mapped_column(ForeignKey('users.id'), nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())
    __table_args__ = (
        UniqueConstraint('company_id', 'id', name='uq_psp_document_company'),
        UniqueConstraint('company_id', 'request_key', name='uq_psp_document_request'),
        UniqueConstraint('company_id', 'internal_registration_id', name='uq_psp_document_registration'),
        ForeignKeyConstraint(['company_id', 'employee_id'], ['employees.company_id', 'employees.id'], name='fk_psp_document_employee'),
        ForeignKeyConstraint(['company_id', 'existing_tax_evidence_id'], ['payroll_employee_tax_evidence.company_id', 'payroll_employee_tax_evidence.id'], name='fk_psp_document_generic_evidence'),
        CheckConstraint('issued_on <= received_on AND (valid_to IS NULL OR valid_from IS NULL OR valid_to >= valid_from)', name='ck_psp_document_dates'),
        CheckConstraint("valid_to_reason IS NULL OR (valid_to IS NOT NULL AND valid_to_reason IN ('age18','review_due','status_loss','other'))", name='ck_psp_document_expiry_reason'),
        CheckConstraint("length(trim(subject_key)) > 0 AND length(trim(internal_registration_id)) > 0 AND length(trim(request_key)) > 0", name='ck_psp_document_identifiers'),
        CheckConstraint("fingerprint ~ '^[0-9a-f]{64}$' AND (content_sha256 IS NULL OR content_sha256 ~ '^[0-9a-f]{64}$')", name='ck_psp_document_hashes'),
        CheckConstraint("(source_kind='uploaded_copy' AND content_bytes IS NOT NULL AND octet_length(content_bytes) BETWEEN 1 AND 8388608 AND content_size=octet_length(content_bytes) AND content_sha256 IS NOT NULL AND content_media_type IS NOT NULL AND archive_reference IS NULL AND existing_tax_evidence_id IS NULL AND source_evidence_snapshot IS NULL) OR (source_kind='paper_archive' AND length(trim(archive_reference))>=8 AND content_bytes IS NULL AND content_sha256 IS NULL AND content_size IS NULL AND content_media_type IS NULL AND existing_tax_evidence_id IS NULL AND source_evidence_snapshot IS NULL) OR (source_kind='existing_tax_evidence' AND existing_tax_evidence_id IS NOT NULL AND source_evidence_snapshot IS NOT NULL AND content_bytes IS NULL AND content_sha256 IS NULL AND content_size IS NULL AND content_media_type IS NULL AND archive_reference IS NULL)", name='ck_psp_document_source'),
    )


class PayrollPSPClaim(Base):
    __tablename__ = 'payroll_psp_claims'
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    company_id: Mapped[int] = mapped_column(ForeignKey('companies.id'), nullable=False)
    employee_id: Mapped[int] = mapped_column(Integer, nullable=False)
    revision: Mapped[int] = mapped_column(Integer, nullable=False)
    supersedes_id: Mapped[int | None] = mapped_column(Integer)
    received_on: Mapped[date] = mapped_column(Date, nullable=False)
    event_kind: Mapped[str] = mapped_column(String(32), nullable=False)
    payload: Mapped[dict] = mapped_column(JSONB, nullable=False)
    request_key: Mapped[str] = mapped_column(String(120), nullable=False)
    fingerprint: Mapped[str] = mapped_column(String(64), nullable=False)
    created_by: Mapped[int] = mapped_column(ForeignKey('users.id'), nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())
    __table_args__ = (
        UniqueConstraint('company_id', 'id', name='uq_psp_claim_company'),
        UniqueConstraint('company_id', 'request_key', name='uq_psp_claim_request'),
        UniqueConstraint('company_id', 'employee_id', 'revision', name='uq_psp_claim_revision'),
        ForeignKeyConstraint(['company_id', 'employee_id'], ['employees.company_id', 'employees.id'], name='fk_psp_claim_employee'),
        ForeignKeyConstraint(['company_id', 'supersedes_id'], ['payroll_psp_claims.company_id', 'payroll_psp_claims.id'], name='fk_psp_claim_parent'),
        CheckConstraint('revision > 0 AND (supersedes_id IS NULL OR supersedes_id <> id)', name='ck_psp_claim_revision'),
        CheckConstraint("fingerprint ~ '^[0-9a-f]{64}$' AND length(trim(request_key)) > 0 AND jsonb_typeof(payload)='object'", name='ck_psp_claim_payload'),
        CheckConstraint("event_kind IN ('application','change','withdrawal','status_event','violation_notice','restoration_evidence')", name='ck_psp_claim_event'),
    )


class PayrollPSPClaimReview(Base):
    __tablename__ = 'payroll_psp_claim_reviews'
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    company_id: Mapped[int] = mapped_column(ForeignKey('companies.id'), nullable=False)
    claim_id: Mapped[int] = mapped_column(Integer, nullable=False)
    decision: Mapped[str] = mapped_column(String(16), nullable=False)
    review_month: Mapped[date] = mapped_column(Date, nullable=False)
    reviewed_fingerprint: Mapped[str] = mapped_column(String(64), nullable=False)
    document_manifest: Mapped[dict] = mapped_column(JSONB, nullable=False)
    document_manifest_sha256: Mapped[str] = mapped_column(String(64), nullable=False)
    normative_version: Mapped[str] = mapped_column(String(150), nullable=False)
    normative_manifest_sha256: Mapped[str] = mapped_column(String(64), nullable=False)
    review_reference: Mapped[str] = mapped_column(String(1000), nullable=False)
    reviewed_by: Mapped[int] = mapped_column(ForeignKey('users.id'), nullable=False)
    reviewed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())
    __table_args__ = (
        UniqueConstraint('company_id', 'id', name='uq_psp_review_company'),
        UniqueConstraint('company_id', 'claim_id', name='uq_psp_review_claim'),
        ForeignKeyConstraint(['company_id', 'claim_id'], ['payroll_psp_claims.company_id', 'payroll_psp_claims.id'], name='fk_psp_review_claim'),
        CheckConstraint("decision IN ('approved','rejected') AND extract(day from review_month)=1", name='ck_psp_review_decision'),
        CheckConstraint("reviewed_fingerprint ~ '^[0-9a-f]{64}$' AND document_manifest_sha256 ~ '^[0-9a-f]{64}$' AND normative_manifest_sha256 ~ '^[0-9a-f]{64}$'", name='ck_psp_review_hashes'),
        CheckConstraint("length(trim(review_reference)) >= 10 AND jsonb_typeof(document_manifest)='object'", name='ck_psp_review_reference'),
    )


class PayrollPSPMonthlyDecision(Base):
    __tablename__ = 'payroll_psp_monthly_decisions'
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    company_id: Mapped[int] = mapped_column(ForeignKey('companies.id'), nullable=False)
    employee_id: Mapped[int] = mapped_column(Integer, nullable=False)
    payroll_period_id: Mapped[int] = mapped_column(Integer, nullable=False)
    income_month: Mapped[date] = mapped_column(Date, nullable=False)
    source_scope_sha256: Mapped[str] = mapped_column(String(64), nullable=False)
    source_snapshot: Mapped[dict] = mapped_column(JSONB, nullable=False)
    decision: Mapped[dict] = mapped_column(JSONB, nullable=False)
    decision_sha256: Mapped[str] = mapped_column(String(64), nullable=False)
    normative_version: Mapped[str] = mapped_column(String(150), nullable=False)
    normative_manifest_sha256: Mapped[str] = mapped_column(String(64), nullable=False)
    created_by: Mapped[int] = mapped_column(ForeignKey('users.id'), nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())
    creation_xid: Mapped[int] = mapped_column(BigInteger, nullable=False, server_default=text('txid_current()'))
    __table_args__ = (
        UniqueConstraint('company_id', 'id', name='uq_psp_decision_company'),
        UniqueConstraint('company_id', 'employee_id', 'income_month', 'source_scope_sha256', name='uq_psp_decision_source'),
        ForeignKeyConstraint(['company_id', 'employee_id'], ['employees.company_id', 'employees.id'], name='fk_psp_decision_employee'),
        ForeignKeyConstraint(['company_id', 'payroll_period_id'], ['payroll_periods.company_id', 'payroll_periods.id'], name='fk_psp_decision_period'),
        CheckConstraint("extract(day from income_month)=1 AND jsonb_typeof(source_snapshot)='object' AND jsonb_typeof(decision)='object'", name='ck_psp_decision_payload'),
        CheckConstraint("source_scope_sha256 ~ '^[0-9a-f]{64}$' AND decision_sha256 ~ '^[0-9a-f]{64}$' AND normative_manifest_sha256 ~ '^[0-9a-f]{64}$'", name='ck_psp_decision_hashes'),
    )


class PayrollCalculationPSPBinding(Base):
    __tablename__ = 'payroll_calculation_psp_bindings'
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    company_id: Mapped[int] = mapped_column(ForeignKey('companies.id'), nullable=False)
    calculation_id: Mapped[int] = mapped_column(Integer, nullable=False)
    decision_id: Mapped[int] = mapped_column(Integer, nullable=False)
    __table_args__ = (
        UniqueConstraint('company_id', 'id', name='uq_psp_binding_company'),
        UniqueConstraint('company_id', 'calculation_id', name='uq_psp_binding_calculation'),
        ForeignKeyConstraint(['company_id', 'calculation_id'], ['payroll_calculations.company_id', 'payroll_calculations.id'], name='fk_psp_binding_calculation'),
        ForeignKeyConstraint(['company_id', 'decision_id'], ['payroll_psp_monthly_decisions.company_id', 'payroll_psp_monthly_decisions.id'], name='fk_psp_binding_decision'),
    )

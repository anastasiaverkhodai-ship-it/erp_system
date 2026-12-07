"""Append-only reviewed tax-policy scopes and payroll revision bindings."""
from datetime import datetime
from sqlalchemy import (BigInteger, CheckConstraint, DateTime, ForeignKey, ForeignKeyConstraint,
                        Integer, JSON, String, UniqueConstraint, func, text)
from sqlalchemy.orm import Mapped, mapped_column
from app.core.database import Base


class PayrollTaxPolicyCorrectionRequest(Base):
    __tablename__ = 'payroll_tax_policy_correction_requests'
    __table_args__ = (
        UniqueConstraint('company_id', 'id', name='uq_tax_policy_request_company'),
        UniqueConstraint('company_id', 'request_key', name='uq_tax_policy_request_key'),
        ForeignKeyConstraint(['company_id', 'employee_id'], ['employees.company_id', 'employees.id'], name='fk_tax_policy_request_employee'),
        ForeignKeyConstraint(['company_id', 'payroll_period_id'], ['payroll_periods.company_id', 'payroll_periods.id'], name='fk_tax_policy_request_period'),
        ForeignKeyConstraint(['company_id', 'calculation_id'], ['payroll_calculations.company_id', 'payroll_calculations.id'], name='fk_tax_policy_request_calculation'),
        ForeignKeyConstraint(['company_id', 'parent_scope_id'], ['payroll_tax_policy_correction_requests.company_id', 'payroll_tax_policy_correction_requests.id'], name='fk_tax_policy_request_parent'),
        CheckConstraint('parent_scope_id IS NULL OR parent_scope_id <> id', name='ck_tax_policy_request_parent'),
        CheckConstraint('length(trim(request_key)) > 0', name='ck_tax_policy_request_key'),
        CheckConstraint("fingerprint ~ '^[0-9a-f]{64}$' AND source_sha256 ~ '^[0-9a-f]{64}$'", name='ck_tax_policy_request_fingerprints'),
    )
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    company_id: Mapped[int] = mapped_column(ForeignKey('companies.id'), nullable=False)
    employee_id: Mapped[int] = mapped_column(Integer, nullable=False)
    payroll_period_id: Mapped[int] = mapped_column(Integer, nullable=False)
    calculation_id: Mapped[int] = mapped_column(Integer, nullable=False)
    request_key: Mapped[str] = mapped_column(String(100), nullable=False)
    fingerprint: Mapped[str] = mapped_column(String(64), nullable=False)
    payload: Mapped[dict] = mapped_column(JSON, nullable=False)
    source_snapshot: Mapped[dict] = mapped_column(JSON, nullable=False)
    source_sha256: Mapped[str] = mapped_column(String(64), nullable=False)
    parent_scope_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    created_by: Mapped[int] = mapped_column(ForeignKey('users.id'), nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())


class PayrollTaxPolicyCorrectionReview(Base):
    __tablename__ = 'payroll_tax_policy_correction_reviews'
    __table_args__ = (
        UniqueConstraint('company_id', 'id', name='uq_tax_policy_review_company'),
        UniqueConstraint('company_id', 'request_id', name='uq_tax_policy_review_request'),
        UniqueConstraint('company_id', 'application_id', name='uq_tax_policy_review_application'),
        ForeignKeyConstraint(['company_id', 'request_id'], ['payroll_tax_policy_correction_requests.company_id', 'payroll_tax_policy_correction_requests.id'], name='fk_tax_policy_review_request'),
        ForeignKeyConstraint(['company_id', 'application_id'], ['payroll_sick_correction_applications.company_id', 'payroll_sick_correction_applications.id'], name='fk_tax_policy_review_application'),
        CheckConstraint("reviewed_fingerprint ~ '^[0-9a-f]{64}$' AND reviewed_source_sha256 ~ '^[0-9a-f]{64}$'", name='ck_tax_policy_review_fingerprints'),
    )
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    company_id: Mapped[int] = mapped_column(ForeignKey('companies.id'), nullable=False)
    request_id: Mapped[int] = mapped_column(Integer, nullable=False)
    application_id: Mapped[int] = mapped_column(Integer, nullable=False)
    reviewed_by: Mapped[int] = mapped_column(ForeignKey('users.id'), nullable=False)
    reviewed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())
    reviewed_fingerprint: Mapped[str] = mapped_column(String(64), nullable=False)
    reviewed_source_sha256: Mapped[str] = mapped_column(String(64), nullable=False)
    creation_xid: Mapped[int] = mapped_column(BigInteger, nullable=False, server_default=text('txid_current()'))


class PayrollCalculationTaxPolicyBinding(Base):
    __tablename__ = 'payroll_calculation_tax_policy_bindings'
    __table_args__ = (
        UniqueConstraint('company_id', 'id', name='uq_tax_policy_binding_company'),
        UniqueConstraint('company_id', 'calculation_id', name='uq_tax_policy_binding_calculation'),
        ForeignKeyConstraint(['company_id', 'calculation_id'], ['payroll_calculations.company_id', 'payroll_calculations.id'], name='fk_tax_policy_binding_calculation'),
        ForeignKeyConstraint(['company_id', 'scope_id'], ['payroll_tax_policy_correction_requests.company_id', 'payroll_tax_policy_correction_requests.id'], name='fk_tax_policy_binding_scope'),
    )
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    company_id: Mapped[int] = mapped_column(ForeignKey('companies.id'), nullable=False)
    calculation_id: Mapped[int] = mapped_column(Integer, nullable=False)
    scope_id: Mapped[int] = mapped_column(Integer, nullable=False)

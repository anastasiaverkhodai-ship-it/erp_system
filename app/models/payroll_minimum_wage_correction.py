"""Append-only independent review of a complete employee-month guarantee correction."""
from datetime import datetime
from sqlalchemy import (BigInteger, CheckConstraint, DateTime, ForeignKey, ForeignKeyConstraint,
                        Integer, String, UniqueConstraint, func, text)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column
from app.core.database import Base


class PayrollMinimumWageCorrectionRequest(Base):
    __tablename__ = 'payroll_minimum_wage_correction_requests'
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    company_id: Mapped[int] = mapped_column(ForeignKey('companies.id'), nullable=False)
    employee_id: Mapped[int] = mapped_column(Integer, nullable=False)
    payroll_period_id: Mapped[int] = mapped_column(Integer, nullable=False)
    calculation_id: Mapped[int] = mapped_column(Integer, nullable=False)
    request_key: Mapped[str] = mapped_column(String(90), nullable=False)
    fingerprint: Mapped[str] = mapped_column(String(64), nullable=False)
    payload: Mapped[dict] = mapped_column(JSONB, nullable=False)
    source_snapshot: Mapped[dict] = mapped_column(JSONB, nullable=False)
    source_sha256: Mapped[str] = mapped_column(String(64), nullable=False)
    created_by: Mapped[int] = mapped_column(ForeignKey('users.id'), nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())
    __table_args__ = (
        UniqueConstraint('company_id', 'id', name='uq_min_wage_request_company'),
        UniqueConstraint('company_id', 'request_key', name='uq_min_wage_request_key'),
        ForeignKeyConstraint(['company_id', 'employee_id'], ['employees.company_id', 'employees.id'], name='fk_min_wage_request_employee'),
        ForeignKeyConstraint(['company_id', 'payroll_period_id'], ['payroll_periods.company_id', 'payroll_periods.id'], name='fk_min_wage_request_period'),
        ForeignKeyConstraint(['company_id', 'calculation_id'], ['payroll_calculations.company_id', 'payroll_calculations.id'], name='fk_min_wage_request_calculation'),
        CheckConstraint("fingerprint ~ '^[0-9a-f]{64}$' AND source_sha256 ~ '^[0-9a-f]{64}$'", name='ck_min_wage_request_hashes'),
        CheckConstraint("length(trim(request_key)) > 0 AND jsonb_typeof(payload)='object' AND jsonb_typeof(source_snapshot)='object'", name='ck_min_wage_request_payload'),
    )


class PayrollMinimumWageCorrectionReview(Base):
    __tablename__ = 'payroll_minimum_wage_correction_reviews'
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    company_id: Mapped[int] = mapped_column(ForeignKey('companies.id'), nullable=False)
    request_id: Mapped[int] = mapped_column(Integer, nullable=False)
    application_id: Mapped[int] = mapped_column(Integer, nullable=False)
    reviewed_fingerprint: Mapped[str] = mapped_column(String(64), nullable=False)
    reviewed_source_sha256: Mapped[str] = mapped_column(String(64), nullable=False)
    reviewed_by: Mapped[int] = mapped_column(ForeignKey('users.id'), nullable=False)
    reviewed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())
    creation_xid: Mapped[int] = mapped_column(BigInteger, nullable=False, server_default=text('txid_current()'))
    __table_args__ = (
        UniqueConstraint('company_id', 'id', name='uq_min_wage_review_company'),
        UniqueConstraint('company_id', 'request_id', name='uq_min_wage_review_request'),
        UniqueConstraint('company_id', 'application_id', name='uq_min_wage_review_application'),
        ForeignKeyConstraint(['company_id', 'request_id'], ['payroll_minimum_wage_correction_requests.company_id', 'payroll_minimum_wage_correction_requests.id'], name='fk_min_wage_review_request'),
        ForeignKeyConstraint(['company_id', 'application_id'], ['payroll_sick_correction_applications.company_id', 'payroll_sick_correction_applications.id'], name='fk_min_wage_review_application'),
        CheckConstraint("reviewed_fingerprint ~ '^[0-9a-f]{64}$' AND reviewed_source_sha256 ~ '^[0-9a-f]{64}$'", name='ck_min_wage_review_hashes'),
    )

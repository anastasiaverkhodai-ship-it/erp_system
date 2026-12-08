"""Additive independently reviewed classifications for frozen manual earnings."""
from datetime import datetime
from sqlalchemy import DateTime,ForeignKey,ForeignKeyConstraint,Integer,JSON,String,UniqueConstraint,func
from sqlalchemy.orm import Mapped,mapped_column
from app.core.database import Base


class PayrollIncomeClassificationRequest(Base):
    __tablename__='payroll_income_classification_requests'
    __table_args__=(
        UniqueConstraint('company_id','id',name='uq_pic_request_company'),
        UniqueConstraint('company_id','request_key',name='uq_pic_request_key'),
        ForeignKeyConstraint(['company_id','line_id'],['payroll_calculation_lines.company_id','payroll_calculation_lines.id'],name='fk_pic_request_line'),
        ForeignKeyConstraint(['company_id','employee_id'],['employees.company_id','employees.id'],name='fk_pic_request_employee'),
        ForeignKeyConstraint(['company_id','payroll_period_id'],['payroll_periods.company_id','payroll_periods.id'],name='fk_pic_request_period'),
    )
    id: Mapped[int]=mapped_column(primary_key=True)
    company_id: Mapped[int]=mapped_column(ForeignKey('companies.id'),nullable=False)
    employee_id: Mapped[int]=mapped_column(Integer,nullable=False)
    payroll_period_id: Mapped[int]=mapped_column(Integer,nullable=False)
    line_id: Mapped[int]=mapped_column(Integer,nullable=False)
    request_key: Mapped[str]=mapped_column(String(90),nullable=False)
    fingerprint: Mapped[str]=mapped_column(String(64),nullable=False)
    payload: Mapped[dict]=mapped_column(JSON,nullable=False)
    source_snapshot: Mapped[dict]=mapped_column(JSON,nullable=False)
    source_sha256: Mapped[str]=mapped_column(String(64),nullable=False)
    created_by: Mapped[int]=mapped_column(ForeignKey('users.id'),nullable=False)
    created_at: Mapped[datetime]=mapped_column(DateTime(timezone=True),server_default=func.now(),nullable=False)


class PayrollIncomeClassificationReview(Base):
    __tablename__='payroll_income_classification_reviews'
    __table_args__=(
        UniqueConstraint('company_id','id',name='uq_pic_review_company'),
        UniqueConstraint('company_id','request_id',name='uq_pic_review_request'),
        UniqueConstraint('company_id','line_id',name='uq_pic_review_line'),
        ForeignKeyConstraint(['company_id','request_id'],['payroll_income_classification_requests.company_id','payroll_income_classification_requests.id'],name='fk_pic_review_request'),
        ForeignKeyConstraint(['company_id','line_id'],['payroll_calculation_lines.company_id','payroll_calculation_lines.id'],name='fk_pic_review_line'),
    )
    id: Mapped[int]=mapped_column(primary_key=True)
    company_id: Mapped[int]=mapped_column(ForeignKey('companies.id'),nullable=False)
    request_id: Mapped[int]=mapped_column(Integer,nullable=False)
    line_id: Mapped[int]=mapped_column(Integer,nullable=False)
    reviewed_by: Mapped[int]=mapped_column(ForeignKey('users.id'),nullable=False)
    reviewed_fingerprint: Mapped[str]=mapped_column(String(64),nullable=False)
    reviewed_source_sha256: Mapped[str]=mapped_column(String(64),nullable=False)
    reviewed_at: Mapped[datetime]=mapped_column(DateTime(timezone=True),server_default=func.now(),nullable=False)

"""Normalized immutable source rows behind reviewed short-period earnings."""
from datetime import date
from decimal import Decimal
from sqlalchemy import CheckConstraint, Date, ForeignKeyConstraint, Integer, Numeric, UniqueConstraint
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped,mapped_column
from app.core.database import Base


class PayrollShortInsuranceEarnings(Base):
    __tablename__='payroll_short_insurance_earnings'
    __table_args__=(
        UniqueConstraint('company_id','id',name='uq_payroll_short_insurance_company'),
        UniqueConstraint('company_id','insurance_evidence_id','period_start',name='uq_payroll_short_insurance_period'),
        ForeignKeyConstraint(['company_id','insurance_evidence_id'],
            ['payroll_insurance_evidence.company_id','payroll_insurance_evidence.id'],
            name='fk_payroll_short_insurance_evidence',ondelete='RESTRICT'),
        CheckConstraint("period_end >= period_start AND date_trunc('month',period_start::timestamp)=date_trunc('month',period_end::timestamp)",name='ck_payroll_short_insurance_dates'),
        CheckConstraint('earnings >= 0 AND eligible_days >= 0 AND eligible_days <= period_end-period_start+1',name='ck_payroll_short_insurance_amounts'),
        CheckConstraint("jsonb_typeof(document)='object'",name='ck_payroll_short_insurance_document'),
    )
    id: Mapped[int]=mapped_column(primary_key=True)
    company_id: Mapped[int]=mapped_column(Integer,nullable=False)
    insurance_evidence_id: Mapped[int]=mapped_column(Integer,nullable=False)
    period_start: Mapped[date]=mapped_column(Date,nullable=False)
    period_end: Mapped[date]=mapped_column(Date,nullable=False)
    earnings: Mapped[Decimal]=mapped_column(Numeric(18,2),nullable=False)
    eligible_days: Mapped[int]=mapped_column(Integer,nullable=False)
    document: Mapped[dict]=mapped_column(JSONB,nullable=False)

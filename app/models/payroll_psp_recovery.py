"""Append-only PSP recovery records. Scratch: not registered or deployed."""
import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB
from app.core.database import Base


def fk(field,table,name):
 return sa.ForeignKeyConstraint(['company_id',field],[table+'.company_id',table+'.id'],name=name,ondelete='RESTRICT')


def common(table,key):
 return (sa.UniqueConstraint('company_id','id',name='uq_'+key+'_company'),
         sa.UniqueConstraint('company_id','request_key',name='uq_'+key+'_request'),
         fk('employee_id','employees','fk_'+key+'_employee'),
         sa.CheckConstraint("fingerprint ~ '^[0-9a-f]{64}$' AND length(trim(request_key))>0",name='ck_'+key+'_fingerprint'))


class PayrollPSPRecoveryEvidence(Base):
 __tablename__='payroll_psp_recovery_evidence'
 id=sa.Column(sa.Integer,primary_key=True)
 company_id=sa.Column(sa.Integer,sa.ForeignKey('companies.id'),nullable=False)
 employee_id=sa.Column(sa.Integer,nullable=False)
 document_id=sa.Column(sa.Integer,nullable=False)
 kind=sa.Column(sa.String(40),nullable=False)
 facts=sa.Column(JSONB,nullable=False)
 source_snapshot=sa.Column(JSONB,nullable=False)
 source_sha256=sa.Column(sa.String(64),nullable=False)
 verification_reference=sa.Column(sa.String(1000),nullable=False)
 request_key=sa.Column(sa.String(120),nullable=False)
 fingerprint=sa.Column(sa.String(64),nullable=False)
 verified_by=sa.Column(sa.Integer,sa.ForeignKey('users.id'),nullable=False)
 verified_at=sa.Column(sa.DateTime(timezone=True),nullable=False,server_default=sa.func.now())
 __table_args__=(*common(__tablename__,'pspre'),fk('document_id','payroll_psp_documents','fk_pspre_document'),
  sa.CheckConstraint("kind IN ('actual_withholding','collection_authority','employer_coverage','employer_repayment','personal_repayment','annual_declaration','event_reversal') AND jsonb_typeof(facts)='object' AND jsonb_typeof(source_snapshot)='object' AND source_sha256 ~ '^[0-9a-f]{64}$' AND length(trim(verification_reference))>=10",name='ck_pspre_proof'))


class PayrollPSPRecoveryCase(Base):
 __tablename__='payroll_psp_recovery_cases'
 id=sa.Column(sa.Integer,primary_key=True)
 company_id=sa.Column(sa.Integer,sa.ForeignKey('companies.id'),nullable=False)
 employee_id=sa.Column(sa.Integer,nullable=False)
 kind=sa.Column(sa.String(20),nullable=False)
 assessed_on=sa.Column(sa.Date,nullable=False)
 principal_amount=sa.Column(sa.Numeric(18,2),nullable=False)
 penalty_amount=sa.Column(sa.Numeric(18,2),nullable=False)
 payload=sa.Column(JSONB,nullable=False)
 source_snapshot=sa.Column(JSONB,nullable=False)
 source_sha256=sa.Column(sa.String(64),nullable=False)
 request_key=sa.Column(sa.String(120),nullable=False)
 fingerprint=sa.Column(sa.String(64),nullable=False)
 created_by=sa.Column(sa.Integer,sa.ForeignKey('users.id'),nullable=False)
 created_at=sa.Column(sa.DateTime(timezone=True),nullable=False,server_default=sa.func.now())
 __table_args__=(*common(__tablename__,'psprc'),
  sa.CheckConstraint("kind IN ('pcu_169_2_4','pcu_169_4_4') AND principal_amount>0 AND principal_amount<>'NaN'::numeric AND penalty_amount=CASE WHEN kind='pcu_169_2_4' THEN principal_amount ELSE 0 END",name='ck_psprc_debt'),
  sa.CheckConstraint("jsonb_typeof(payload)='object' AND jsonb_typeof(source_snapshot)='object' AND source_sha256 ~ '^[0-9a-f]{64}$'",name='ck_psprc_source'))


class PayrollPSPRecoveryReview(Base):
 __tablename__='payroll_psp_recovery_reviews'
 id=sa.Column(sa.Integer,primary_key=True)
 company_id=sa.Column(sa.Integer,sa.ForeignKey('companies.id'),nullable=False)
 case_id=sa.Column(sa.Integer,nullable=False)
 reviewed_fingerprint=sa.Column(sa.String(64),nullable=False)
 reviewed_source_sha256=sa.Column(sa.String(64),nullable=False)
 recognition_journal_id=sa.Column(sa.Integer,nullable=False)
 employee_receivable_account_id=sa.Column(sa.Integer,nullable=False)
 penalty_liability_account_id=sa.Column(sa.Integer)
 review_reference=sa.Column(sa.String(1000),nullable=False)
 reviewed_by=sa.Column(sa.Integer,sa.ForeignKey('users.id'),nullable=False)
 reviewed_at=sa.Column(sa.DateTime(timezone=True),nullable=False,server_default=sa.func.now())
 creation_xid=sa.Column(sa.BigInteger,nullable=False,server_default=sa.text('txid_current()'))
 __table_args__=(sa.UniqueConstraint('company_id','id',name='uq_psprv_company'),sa.UniqueConstraint('company_id','case_id',name='uq_psprv_case'),
  sa.UniqueConstraint('company_id','recognition_journal_id',name='uq_psprv_penalty_journal'),
  fk('case_id','payroll_psp_recovery_cases','fk_psprv_case'),fk('recognition_journal_id','journal_entries','fk_psprv_journal'),fk('penalty_liability_account_id','accounts','fk_psprv_account'),fk('employee_receivable_account_id','accounts','fk_psprv_receivable'),
  sa.CheckConstraint("reviewed_fingerprint ~ '^[0-9a-f]{64}$' AND reviewed_source_sha256 ~ '^[0-9a-f]{64}$' AND length(trim(review_reference))>=10",name='ck_psprv_review'))


class PayrollPSPRecoveryEvent(Base):
 __tablename__='payroll_psp_recovery_events'
 id=sa.Column(sa.Integer,primary_key=True)
 company_id=sa.Column(sa.Integer,sa.ForeignKey('companies.id'),nullable=False)
 employee_id=sa.Column(sa.Integer,nullable=False)
 case_id=sa.Column(sa.Integer,nullable=False)
 kind=sa.Column(sa.String(24),nullable=False)
 occurred_on=sa.Column(sa.Date,nullable=False)
 principal_amount=sa.Column(sa.Numeric(18,2),nullable=False)
 penalty_amount=sa.Column(sa.Numeric(18,2),nullable=False)
 income_calculation_id=sa.Column(sa.Integer)
 journal_entry_id=sa.Column(sa.Integer)
 disbursement_id=sa.Column(sa.Integer)
 evidence_id=sa.Column(sa.Integer)
 reverses_id=sa.Column(sa.Integer)
 source_snapshot=sa.Column(JSONB,nullable=False)
 source_sha256=sa.Column(sa.String(64),nullable=False)
 request_key=sa.Column(sa.String(120),nullable=False)
 fingerprint=sa.Column(sa.String(64),nullable=False)
 created_by=sa.Column(sa.Integer,sa.ForeignKey('users.id'),nullable=False)
 created_at=sa.Column(sa.DateTime(timezone=True),nullable=False,server_default=sa.func.now())
 creation_xid=sa.Column(sa.BigInteger,nullable=False,server_default=sa.text('txid_current()'))
 __table_args__=(*common(__tablename__,'psprev'),sa.UniqueConstraint('company_id','reverses_id',name='uq_psprev_reversal'),sa.UniqueConstraint('company_id','journal_entry_id',name='uq_psprev_journal'),
  fk('case_id','payroll_psp_recovery_cases','fk_psprev_case'),fk('journal_entry_id','journal_entries','fk_psprev_journal'),fk('income_calculation_id','payroll_calculations','fk_psprev_income'),fk('disbursement_id','payroll_disbursements','fk_psprev_payment'),
  fk('evidence_id','payroll_psp_recovery_evidence','fk_psprev_evidence'),fk('reverses_id','payroll_psp_recovery_events','fk_psprev_reverses'),
  sa.CheckConstraint("kind IN ('withholding','taxpayer_payment','annual_transfer','reversal') AND (journal_entry_id IS NULL)=(kind='annual_transfer' OR (kind='reversal' AND source_snapshot->'original'->>'kind'='annual_transfer')) AND principal_amount>=0 AND penalty_amount>=0 AND principal_amount+penalty_amount>0 AND principal_amount<>'NaN'::numeric AND penalty_amount<>'NaN'::numeric",name='ck_psprev_amount'),
  sa.CheckConstraint("jsonb_typeof(source_snapshot)='object' AND source_sha256 ~ '^[0-9a-f]{64}$' AND ((kind='withholding' AND income_calculation_id IS NOT NULL AND reverses_id IS NULL) OR (kind IN ('taxpayer_payment','annual_transfer') AND evidence_id IS NOT NULL AND income_calculation_id IS NULL AND disbursement_id IS NULL AND reverses_id IS NULL) OR (kind='reversal' AND reverses_id IS NOT NULL AND income_calculation_id IS NULL AND disbursement_id IS NULL))",name='ck_psprev_source'))


class PayrollPSPRestorationProof(Base):
 __tablename__='payroll_psp_restoration_proofs'
 id=sa.Column(sa.Integer,primary_key=True)
 company_id=sa.Column(sa.Integer,sa.ForeignKey('companies.id'),nullable=False)
 employee_id=sa.Column(sa.Integer,nullable=False)
 case_id=sa.Column(sa.Integer,nullable=False)
 fully_repaid_on=sa.Column(sa.Date,nullable=False)
 eligible_from=sa.Column(sa.Date,nullable=False)
 source_snapshot=sa.Column(JSONB,nullable=False)
 source_sha256=sa.Column(sa.String(64),nullable=False)
 request_key=sa.Column(sa.String(120),nullable=False)
 fingerprint=sa.Column(sa.String(64),nullable=False)
 created_by=sa.Column(sa.Integer,sa.ForeignKey('users.id'),nullable=False)
 created_at=sa.Column(sa.DateTime(timezone=True),nullable=False,server_default=sa.func.now())
 __table_args__=(*common(__tablename__,'psprp'),fk('case_id','payroll_psp_recovery_cases','fk_psprp_case'),
  sa.CheckConstraint("eligible_from=(date_trunc('month',fully_repaid_on::timestamp)+interval '1 month')::date AND jsonb_typeof(source_snapshot)='object' AND source_sha256 ~ '^[0-9a-f]{64}$'",name='ck_psprp_source'))

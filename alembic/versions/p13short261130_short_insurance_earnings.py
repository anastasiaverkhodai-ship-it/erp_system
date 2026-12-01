"""Reviewed actual earnings for employment without a completed reference month."""
from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB
revision='p13short261130'
down_revision='p13ext261130'
branch_labels=None
depends_on=None
OLD="source_type IN ('earnings_history','payroll_calculation','insurance_service_evidence','replacement_salary_rate')"
NEW="source_type IN ('earnings_history','payroll_calculation','insurance_service_evidence','replacement_salary_rate','short_insurance_earnings')"


def upgrade():
    op.add_column('payroll_insurance_evidence',sa.Column('short_earnings',JSONB(none_as_null=True),nullable=True))
    op.create_check_constraint('ck_payroll_insurance_short_earnings','payroll_insurance_evidence',"short_earnings IS NULL OR jsonb_typeof(short_earnings) = 'object'")
    op.create_table('payroll_short_insurance_earnings',
        sa.Column('id',sa.Integer(),primary_key=True),
        sa.Column('company_id',sa.Integer(),nullable=False),
        sa.Column('insurance_evidence_id',sa.Integer(),nullable=False),
        sa.Column('period_start',sa.Date(),nullable=False),sa.Column('period_end',sa.Date(),nullable=False),
        sa.Column('earnings',sa.Numeric(18,2),nullable=False),sa.Column('eligible_days',sa.Integer(),nullable=False),
        sa.Column('document',JSONB(),nullable=False),
        sa.UniqueConstraint('company_id','id',name='uq_payroll_short_insurance_company'),
        sa.UniqueConstraint('company_id','insurance_evidence_id','period_start',name='uq_payroll_short_insurance_period'),
        sa.ForeignKeyConstraint(['company_id','insurance_evidence_id'],['payroll_insurance_evidence.company_id','payroll_insurance_evidence.id'],name='fk_payroll_short_insurance_evidence',ondelete='RESTRICT'),
        sa.CheckConstraint("period_end >= period_start AND date_trunc('month',period_start::timestamp)=date_trunc('month',period_end::timestamp)",name='ck_payroll_short_insurance_dates'),
        sa.CheckConstraint('earnings >= 0 AND eligible_days >= 0 AND eligible_days <= period_end-period_start+1',name='ck_payroll_short_insurance_amounts'),
        sa.CheckConstraint("jsonb_typeof(document)='object'",name='ck_payroll_short_insurance_document'))
    op.drop_constraint('ck_payroll_sick_leave_source_type','payroll_sick_leave_calculation_sources',type_='check')
    op.create_check_constraint('ck_payroll_sick_leave_source_type','payroll_sick_leave_calculation_sources',NEW)
    op.execute("""CREATE FUNCTION payroll_short_earnings_freeze() RETURNS trigger LANGUAGE plpgsql AS $$
    DECLARE review_status text;
    BEGIN
        IF TG_OP <> 'INSERT' THEN
            RAISE EXCEPTION 'Actual short insurance earnings are immutable' USING ERRCODE='23514';
        END IF;
        SELECT status INTO review_status FROM payroll_insurance_evidence
        WHERE company_id=NEW.company_id AND id=NEW.insurance_evidence_id FOR UPDATE;
        IF review_status IS DISTINCT FROM 'pending' THEN
            RAISE EXCEPTION 'Actual earnings require a pending evidence packet' USING ERRCODE='23514';
        END IF;
        RETURN NEW;
    END $$""")
    op.execute("""CREATE TRIGGER trg_payroll_short_earnings_freeze BEFORE INSERT OR UPDATE OR DELETE
        ON payroll_short_insurance_earnings FOR EACH ROW EXECUTE FUNCTION payroll_short_earnings_freeze()""")
    op.execute("""CREATE FUNCTION payroll_short_evidence_freeze() RETURNS trigger LANGUAGE plpgsql AS $$ BEGIN
        IF OLD.status <> 'pending' AND (OLD.short_earnings IS NOT NULL OR (TG_OP='UPDATE' AND NEW.short_earnings IS NOT NULL)) THEN
            RAISE EXCEPTION 'Reviewed short earnings evidence is immutable' USING ERRCODE='23514';
        END IF;
        IF TG_OP='UPDATE' THEN RETURN NEW; END IF; RETURN OLD;
    END $$""")
    op.execute("""CREATE TRIGGER trg_payroll_short_evidence_freeze BEFORE UPDATE OR DELETE ON payroll_insurance_evidence
        FOR EACH ROW EXECUTE FUNCTION payroll_short_evidence_freeze()""")


def downgrade():
    op.execute("""DO $$ BEGIN
        IF EXISTS (SELECT 1 FROM payroll_short_insurance_earnings)
            OR EXISTS (SELECT 1 FROM payroll_insurance_evidence WHERE short_earnings IS NOT NULL)
            OR EXISTS (SELECT 1 FROM payroll_sick_leave_calculation_sources WHERE source_type='short_insurance_earnings') THEN
            RAISE EXCEPTION 'Actual short insurance earnings must be preserved';
        END IF;
    END $$""")
    op.execute('DROP TRIGGER trg_payroll_short_evidence_freeze ON payroll_insurance_evidence')
    op.execute('DROP FUNCTION payroll_short_evidence_freeze()')
    op.drop_table('payroll_short_insurance_earnings')
    op.execute('DROP FUNCTION payroll_short_earnings_freeze()')
    op.drop_constraint('ck_payroll_sick_leave_source_type','payroll_sick_leave_calculation_sources',type_='check')
    op.create_check_constraint('ck_payroll_sick_leave_source_type','payroll_sick_leave_calculation_sources',OLD)
    op.drop_constraint('ck_payroll_insurance_short_earnings','payroll_insurance_evidence',type_='check')
    op.drop_column('payroll_insurance_evidence','short_earnings')

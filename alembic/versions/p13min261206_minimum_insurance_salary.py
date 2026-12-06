"""Retain reviewed proof for a minimum-wage insurance salary basis."""
from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB
revision='p13min261206'
down_revision='p13empty261205'
branch_labels=None
depends_on=None

OLD="source_type IN ('earnings_history','payroll_calculation','insurance_service_evidence','replacement_salary_rate','short_insurance_earnings')"
NEW="source_type IN ('earnings_history','payroll_calculation','insurance_service_evidence','replacement_salary_rate','short_insurance_earnings','replacement_minimum_wage_evidence')"

def upgrade():
    op.drop_constraint('ck_payroll_sick_leave_source_type','payroll_sick_leave_calculation_sources',type_='check')
    op.create_check_constraint('ck_payroll_sick_leave_source_type','payroll_sick_leave_calculation_sources',NEW)
    op.add_column('payroll_insurance_evidence',sa.Column('minimum_salary',JSONB(none_as_null=True),nullable=True))
    op.create_check_constraint('ck_payroll_insurance_minimum_salary','payroll_insurance_evidence',"minimum_salary IS NULL OR jsonb_typeof(minimum_salary)='object'")
    op.execute("""CREATE FUNCTION payroll_minimum_salary_freeze() RETURNS trigger LANGUAGE plpgsql AS $$ BEGIN
        IF OLD.status <> 'pending' AND (OLD.minimum_salary IS NOT NULL OR (TG_OP='UPDATE' AND NEW.minimum_salary IS NOT NULL)) THEN
            RAISE EXCEPTION 'Reviewed minimum salary is immutable' USING ERRCODE='23514';
        END IF;
        IF TG_OP='UPDATE' THEN RETURN NEW; END IF; RETURN OLD;
    END $$""")
    op.execute("""CREATE TRIGGER trg_payroll_minimum_salary_freeze BEFORE UPDATE OR DELETE ON payroll_insurance_evidence
        FOR EACH ROW EXECUTE FUNCTION payroll_minimum_salary_freeze()""")

def downgrade():
    op.execute("""DO $$ BEGIN
        IF EXISTS (SELECT 1 FROM payroll_insurance_evidence WHERE minimum_salary IS NOT NULL) OR EXISTS (SELECT 1 FROM payroll_sick_leave_calculation_sources WHERE source_type='replacement_minimum_wage_evidence') THEN
            RAISE EXCEPTION 'Minimum salary evidence must be preserved';
        END IF;
    END $$""")
    op.execute('DROP TRIGGER trg_payroll_minimum_salary_freeze ON payroll_insurance_evidence')
    op.execute('DROP FUNCTION payroll_minimum_salary_freeze()')
    op.drop_constraint('ck_payroll_insurance_minimum_salary','payroll_insurance_evidence',type_='check')
    op.drop_column('payroll_insurance_evidence','minimum_salary')

    op.drop_constraint('ck_payroll_sick_leave_source_type','payroll_sick_leave_calculation_sources',type_='check')
    op.create_check_constraint('ck_payroll_sick_leave_source_type','payroll_sick_leave_calculation_sources',OLD)

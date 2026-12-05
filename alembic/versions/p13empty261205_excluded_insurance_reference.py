"""Retain reviewed absence proof for completed insurance reference months."""
from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB
revision='p13empty261205'
down_revision='p13short261130'
branch_labels=None
depends_on=None

def upgrade():
    op.add_column('payroll_insurance_evidence',sa.Column('excluded_reference',JSONB(none_as_null=True),nullable=True))
    op.create_check_constraint('ck_payroll_insurance_excluded_reference','payroll_insurance_evidence',"excluded_reference IS NULL OR jsonb_typeof(excluded_reference)='object'")
    op.execute("""CREATE FUNCTION payroll_excluded_reference_freeze() RETURNS trigger LANGUAGE plpgsql AS $$ BEGIN
        IF OLD.status <> 'pending' AND (OLD.excluded_reference IS NOT NULL OR (TG_OP='UPDATE' AND NEW.excluded_reference IS NOT NULL)) THEN
            RAISE EXCEPTION 'Reviewed excluded reference is immutable' USING ERRCODE='23514';
        END IF;
        IF TG_OP='UPDATE' THEN RETURN NEW; END IF; RETURN OLD;
    END $$""")
    op.execute("""CREATE TRIGGER trg_payroll_excluded_reference_freeze BEFORE UPDATE OR DELETE ON payroll_insurance_evidence
        FOR EACH ROW EXECUTE FUNCTION payroll_excluded_reference_freeze()""")

def downgrade():
    op.execute("""DO $$ BEGIN
        IF EXISTS (SELECT 1 FROM payroll_insurance_evidence WHERE excluded_reference IS NOT NULL) THEN
            RAISE EXCEPTION 'Excluded reference evidence must be preserved';
        END IF;
    END $$""")
    op.execute('DROP TRIGGER trg_payroll_excluded_reference_freeze ON payroll_insurance_evidence')
    op.execute('DROP FUNCTION payroll_excluded_reference_freeze()')
    op.drop_constraint('ck_payroll_insurance_excluded_reference','payroll_insurance_evidence',type_='check')
    op.drop_column('payroll_insurance_evidence','excluded_reference')

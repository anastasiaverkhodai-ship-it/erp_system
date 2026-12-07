"""Preserve reviewed classifications for completed insurance reference months."""
from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB
revision='p13ref261207'
down_revision='p13min261206'
branch_labels=None
depends_on=None

def upgrade():
    op.add_column('payroll_insurance_evidence',sa.Column('reference_absences',JSONB(none_as_null=True),nullable=True))
    op.create_check_constraint('ck_payroll_insurance_reference_absences','payroll_insurance_evidence',"reference_absences IS NULL OR jsonb_typeof(reference_absences)='object'")
    op.execute("""CREATE FUNCTION payroll_reference_absences_freeze() RETURNS trigger LANGUAGE plpgsql AS $$ BEGIN
        IF OLD.status <> 'pending' AND (OLD.reference_absences IS NOT NULL OR (TG_OP='UPDATE' AND NEW.reference_absences IS NOT NULL)) THEN
            RAISE EXCEPTION 'Reviewed reference absences are immutable' USING ERRCODE='23514';
        END IF;
        IF TG_OP='UPDATE' THEN RETURN NEW; END IF; RETURN OLD;
    END $$""")
    op.execute("""CREATE TRIGGER trg_payroll_reference_absences_freeze BEFORE UPDATE OR DELETE ON payroll_insurance_evidence
        FOR EACH ROW EXECUTE FUNCTION payroll_reference_absences_freeze()""")

def downgrade():
    op.execute("""DO $$ BEGIN
        IF EXISTS (SELECT 1 FROM payroll_insurance_evidence WHERE reference_absences IS NOT NULL) THEN
            RAISE EXCEPTION 'Reference absence evidence must be preserved';
        END IF;
    END $$""")
    op.execute('DROP TRIGGER trg_payroll_reference_absences_freeze ON payroll_insurance_evidence')
    op.execute('DROP FUNCTION payroll_reference_absences_freeze()')
    op.drop_constraint('ck_payroll_insurance_reference_absences','payroll_insurance_evidence',type_='check')
    op.drop_column('payroll_insurance_evidence','reference_absences')

"""Retain independently reviewed child-care medical evidence.

Downgrade refuses to discard any retained child-care evidence.
"""
from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB
revision = 'p13care261129'
down_revision = 'p13ins261129'
branch_labels = None
depends_on = None


def upgrade():
    op.add_column('payroll_insurance_evidence', sa.Column('child_care', JSONB(none_as_null=True), nullable=True))
    op.create_check_constraint('ck_payroll_insurance_child_care', 'payroll_insurance_evidence',
                               "child_care IS NULL OR jsonb_typeof(child_care) = 'object'")
    op.execute("""CREATE FUNCTION payroll_child_care_review_freeze() RETURNS trigger
    LANGUAGE plpgsql AS $$ BEGIN
        IF OLD.status <> 'pending' AND (OLD.child_care IS NOT NULL
            OR (TG_OP = 'UPDATE' AND NEW.child_care IS NOT NULL)) THEN
            RAISE EXCEPTION 'Reviewed child-care evidence is immutable' USING ERRCODE = '23514';
        END IF;
        IF TG_OP = 'UPDATE' THEN RETURN NEW; END IF;
        RETURN OLD;
    END $$""")
    op.execute("""CREATE TRIGGER trg_payroll_child_care_review_freeze
        BEFORE UPDATE OR DELETE ON payroll_insurance_evidence FOR EACH ROW
        EXECUTE FUNCTION payroll_child_care_review_freeze()""")


def downgrade():
    op.execute("""DO $$ BEGIN
        IF EXISTS (SELECT 1 FROM payroll_insurance_evidence WHERE child_care IS NOT NULL) THEN
            RAISE EXCEPTION 'Child-care evidence must be preserved';
        END IF;
    END $$""")
    op.execute('DROP TRIGGER trg_payroll_child_care_review_freeze ON payroll_insurance_evidence')
    op.execute('DROP FUNCTION payroll_child_care_review_freeze()')
    op.drop_constraint('ck_payroll_insurance_child_care', 'payroll_insurance_evidence', type_='check')
    op.drop_column('payroll_insurance_evidence', 'child_care')

"""Additional documented ordinary-incapacity entitlements, Law 1105 art.17(1)(5).

No change to existing evidence/review guards or saved benefit calculations.
"""
from alembic import op

revision = 'p13ins261129'
down_revision = 'p13agg261119'
branch_labels = None
depends_on = None

OLD = "entitlement IN ('standard','chornobyl_1_3','veteran','rehabilitated')"
NEW = "entitlement IN ('standard','chornobyl_1_3','veteran','rehabilitated','maidan_victim','fallen_veteran_defender_family','nazi_persecution_victim','eligible_blood_donor')"


def upgrade():
    op.drop_constraint('ck_payroll_insurance_entitlement', 'payroll_insurance_evidence', type_='check')
    op.create_check_constraint('ck_payroll_insurance_entitlement', 'payroll_insurance_evidence', NEW)


def downgrade():
    op.execute("""DO $$ BEGIN
        IF EXISTS (SELECT 1 FROM payroll_insurance_evidence WHERE NOT (""" + OLD + """)) THEN
            RAISE EXCEPTION 'Documented insurance entitlement history must be preserved';
        END IF;
    END $$""")
    op.drop_constraint('ck_payroll_insurance_entitlement', 'payroll_insurance_evidence', type_='check')
    op.create_check_constraint('ck_payroll_insurance_entitlement', 'payroll_insurance_evidence', OLD)

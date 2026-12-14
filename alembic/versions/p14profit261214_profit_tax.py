"""Keep profit tax settings and calculations as company-scoped, immutable revisions."""
from alembic import op
import sqlalchemy as sa


revision = "p14profit261214"
down_revision = "p13annex261213"
branch_labels = None
depends_on = None

_COMMON = """
    id INTEGER GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    company_id INTEGER NOT NULL,
    tax_year INTEGER NOT NULL CONSTRAINT ck_profit_PREFIX_tax_year CHECK (tax_year = 2026),
    revision INTEGER NOT NULL CONSTRAINT ck_profit_PREFIX_revision CHECK (revision > 0),
    reason VARCHAR(240) CONSTRAINT ck_profit_PREFIX_reason CHECK (revision = 1 OR reason IS NOT NULL AND length(btrim(reason)) >= 3),
    request_key VARCHAR(100) NOT NULL CONSTRAINT ck_profit_PREFIX_request_key CHECK (request_key COLLATE "C" ~ '^[A-Za-z0-9._:-]{8,100}$'),
    request_hash VARCHAR(64) NOT NULL CONSTRAINT ck_profit_PREFIX_request_hash CHECK (request_hash ~ '^[0-9a-f]{64}$'),
    actor_id INTEGER NOT NULL REFERENCES users(id),
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    UNIQUE(company_id, request_key),
"""

_GUARD = """
CREATE FUNCTION erp_profit_tax_revision() RETURNS trigger
LANGUAGE plpgsql SET search_path = pg_catalog, __SCHEMA__, pg_temp AS $$
DECLARE
    needs text;
    latest integer;
    profile profit_tax_profiles%ROWTYPE;
BEGIN
    IF TG_OP <> 'INSERT' THEN
        RAISE EXCEPTION 'Immutable profit tax history' USING ERRCODE = '23514';
    END IF;
    PERFORM 1 FROM companies WHERE id=NEW.company_id AND is_active
        AND chart_of_accounts_template='general_291' FOR UPDATE;
    IF NOT FOUND THEN
        RAISE EXCEPTION 'Company or chart unavailable' USING ERRCODE = '23514';
    END IF;
    needs := CASE WHEN TG_TABLE_NAME='profit_tax_profiles' THEN 'companies.update'
                  ELSE 'journal_entries.approve' END;
    IF NOT EXISTS (
        SELECT 1 FROM user_companies m JOIN users u ON u.id=m.user_id AND u.is_active
        JOIN user_company_roles a ON a.user_id=m.user_id AND a.company_id=m.company_id AND a.is_active
        JOIN role_permissions rp ON rp.role_id=a.role_id JOIN permissions p ON p.id=rp.permission_id
        WHERE m.user_id=NEW.actor_id AND m.company_id=NEW.company_id AND p.name IN (needs,'journal_entries.read')
        HAVING count(DISTINCT p.name)=2
    ) THEN
        RAISE EXCEPTION 'Inactive or unauthorized actor' USING ERRCODE = '42501';
    END IF;
    SELECT * INTO profile FROM profit_tax_profiles
    WHERE company_id=NEW.company_id AND tax_year=NEW.tax_year ORDER BY revision DESC LIMIT 1;
    IF TG_TABLE_NAME='profit_tax_profiles' THEN
        latest := profile.revision;
    ELSE
        IF profile.id IS DISTINCT FROM NEW.profile_id
           OR (profile.prior_income <= 40000000 AND NEW.period_end <> DATE '2026-12-31')
           OR (NEW.payload->>'company_id')::integer IS DISTINCT FROM NEW.company_id
           OR (NEW.payload->>'profile_id')::integer IS DISTINCT FROM NEW.profile_id
           OR (NEW.payload->>'period_end')::date IS DISTINCT FROM NEW.period_end
           OR jsonb_typeof(NEW.payload->'lines') IS DISTINCT FROM 'array'
           OR NEW.payload->>'official_generation' IS DISTINCT FROM 'BLOCKED' THEN
            RAISE EXCEPTION 'Invalid tax draft references' USING ERRCODE = '23514';
        END IF;
        SELECT max(revision) INTO latest FROM profit_tax_drafts
        WHERE company_id=NEW.company_id AND period_end=NEW.period_end;
    END IF;
    IF NEW.revision <> coalesce(latest,0)+1 THEN
        RAISE EXCEPTION 'Stale profit tax revision' USING ERRCODE = '23514';
    END IF;
    NEW.created_at := clock_timestamp();
    RETURN NEW;
END $$;
"""


def upgrade():
    op.execute("CREATE TABLE profit_tax_profiles (" + _COMMON.replace("PREFIX", "profile") + """
        regime VARCHAR(32) NOT NULL CONSTRAINT ck_profit_profile_regime CHECK (regime='standard_resident'),
        prior_income NUMERIC(18,2) NOT NULL CONSTRAINT ck_profit_profile_prior_income CHECK (prior_income >= 0 AND prior_income < 1e16),
        source VARCHAR(240) NOT NULL CONSTRAINT ck_profit_profile_source CHECK (length(btrim(source)) >= 3),
        FOREIGN KEY(company_id) REFERENCES companies(id),
        UNIQUE(company_id, tax_year, revision),
        UNIQUE(company_id, tax_year, id)
    )""")
    op.execute("CREATE TABLE profit_tax_drafts (" + _COMMON.replace("PREFIX", "draft") + """
        profile_id INTEGER NOT NULL,
        period_end DATE NOT NULL CONSTRAINT ck_profit_draft_period_end CHECK (period_end IN ('2026-03-31','2026-06-30','2026-09-30','2026-12-31')),
        payload JSONB NOT NULL CONSTRAINT ck_profit_draft_payload CHECK (jsonb_typeof(payload)='object' AND payload->>'kind' IS NOT DISTINCT FROM 'internal'),
        digest VARCHAR(64) NOT NULL CONSTRAINT ck_profit_draft_digest CHECK (digest ~ '^[0-9a-f]{64}$'),
        FOREIGN KEY(company_id,tax_year,profile_id) REFERENCES profit_tax_profiles(company_id,tax_year,id),
        UNIQUE(company_id, period_end, revision),
        UNIQUE(company_id, id)
    )""")
    db = op.get_bind()
    schema = db.dialect.identifier_preparer.quote_identifier(db.scalar(sa.text("SELECT current_schema()")))
    op.execute(_GUARD.replace("__SCHEMA__", schema))
    for table in ("profit_tax_profiles", "profit_tax_drafts"):
        op.execute(f"""CREATE TRIGGER {table}_insert BEFORE INSERT ON {table}
            FOR EACH ROW EXECUTE FUNCTION erp_profit_tax_revision()""")
        op.execute(f"""CREATE TRIGGER {table}_protect BEFORE UPDATE OR DELETE OR TRUNCATE ON {table}
            FOR EACH STATEMENT EXECUTE FUNCTION erp_profit_tax_revision()""")
        op.execute(f"REVOKE ALL ON TABLE {table} FROM PUBLIC, erp_user")
        op.execute(f"REVOKE ALL ON SEQUENCE {table}_id_seq FROM PUBLIC, erp_user")
        op.execute(f"GRANT SELECT, INSERT ON TABLE {table} TO erp_user")
    op.execute("REVOKE ALL ON FUNCTION erp_profit_tax_revision() FROM PUBLIC")


def downgrade():
    op.execute("LOCK TABLE profit_tax_profiles, profit_tax_drafts IN ACCESS EXCLUSIVE MODE")
    op.execute("""
        DO $$ BEGIN
            IF EXISTS (SELECT 1 FROM profit_tax_profiles) OR EXISTS (SELECT 1 FROM profit_tax_drafts) THEN
                RAISE EXCEPTION 'Cannot remove profit tax history' USING ERRCODE='23514';
            END IF;
        END $$;
    """)
    op.drop_table("profit_tax_drafts")
    op.drop_table("profit_tax_profiles")
    op.execute("DROP FUNCTION erp_profit_tax_revision()")

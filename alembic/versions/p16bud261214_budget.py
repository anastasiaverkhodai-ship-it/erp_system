"""Company budget history. The ledger, prior reports and their grants stay intact."""
from alembic import op
import sqlalchemy as sa


revision = "p16bud261214"
down_revision = "p15mgmt261214"
branch_labels = None
depends_on = None


_GUARD = """
CREATE FUNCTION erp_budget_history() RETURNS trigger
LANGUAGE plpgsql SET search_path = pg_catalog, __SCHEMA__, pg_temp AS $$
DECLARE
    prior budget_plans%ROWTYPE;
    item jsonb;
    ordinal integer;
    metric text;
    fields text[] := ARRAY['sales','purchases','payroll','opex','capex','cash_in','cash_out'];
    amount_pattern text := '^(0|[1-9][0-9]{0,15})[.][0-9]{2}$';
BEGIN
    IF TG_OP <> 'INSERT' THEN
        RAISE EXCEPTION 'Immutable budget history' USING ERRCODE = '23514';
    END IF;
    PERFORM 1 FROM companies WHERE id=NEW.company_id AND is_active
        AND chart_of_accounts_template='general_291' FOR UPDATE;
    IF NOT FOUND THEN
        RAISE EXCEPTION 'Inactive company or unsupported chart' USING ERRCODE = '23514';
    END IF;
    IF NOT EXISTS (
        SELECT 1 FROM user_companies m JOIN users u ON u.id=m.user_id AND u.is_active
        JOIN user_company_roles a ON a.user_id=m.user_id AND a.company_id=m.company_id AND a.is_active
        JOIN role_permissions rp ON rp.role_id=a.role_id JOIN permissions p ON p.id=rp.permission_id
        WHERE m.user_id=NEW.actor_id AND m.company_id=NEW.company_id
          AND p.name IN ('journal_entries.read','reports.read','journal_entries.approve')
        HAVING count(DISTINCT p.name)=3
    ) THEN
        RAISE EXCEPTION 'Unauthorized budget actor' USING ERRCODE = '42501';
    END IF;
    SELECT * INTO prior FROM budget_plans
     WHERE company_id=NEW.company_id AND year=NEW.year AND scenario=NEW.scenario
     ORDER BY revision DESC LIMIT 1;
    IF NEW.replaces_id IS DISTINCT FROM prior.id OR NEW.revision <> coalesce(prior.revision,0)+1
        OR NEW.payload = prior.payload THEN
        RAISE EXCEPTION 'Stale or duplicate budget' USING ERRCODE = '23514';
    END IF;
    IF NEW.derived_from_id IS NOT NULL AND NOT EXISTS (
        SELECT 1 FROM budget_plans WHERE company_id=NEW.company_id AND id=NEW.derived_from_id
    ) THEN
        RAISE EXCEPTION 'Invalid budget source' USING ERRCODE = '23514';
    END IF;
    IF jsonb_typeof(NEW.payload) IS DISTINCT FROM 'object'
        OR NEW.payload - ARRAY['year','scenario','opening_cash','months'] <> '{}'::jsonb
        OR NEW.payload->'year' IS DISTINCT FROM to_jsonb(NEW.year)
        OR NEW.payload->'scenario' IS DISTINCT FROM to_jsonb(NEW.scenario)
        OR jsonb_typeof(NEW.payload->'opening_cash') IS DISTINCT FROM 'string'
        OR (NEW.payload->>'opening_cash') COLLATE "C" !~ amount_pattern
        OR jsonb_typeof(NEW.payload->'months') IS DISTINCT FROM 'array' THEN
        RAISE EXCEPTION 'Invalid budget header' USING ERRCODE = '23514';
    END IF;
    IF jsonb_array_length(NEW.payload->'months') <> 12 THEN
        RAISE EXCEPTION 'Incomplete annual budget' USING ERRCODE = '23514';
    END IF;
    FOR item, ordinal IN SELECT * FROM jsonb_array_elements(NEW.payload->'months') WITH ORDINALITY LOOP
        IF jsonb_typeof(item) IS DISTINCT FROM 'object'
            OR item->'month' IS DISTINCT FROM to_jsonb(ordinal)
            OR (item - fields - 'month') <> '{}'::jsonb THEN
            RAISE EXCEPTION 'Invalid budget calendar' USING ERRCODE = '23514';
        END IF;
        FOREACH metric IN ARRAY fields LOOP
            IF jsonb_typeof(item->metric) IS DISTINCT FROM 'string'
                OR (item->>metric) COLLATE "C" !~ amount_pattern THEN
                RAISE EXCEPTION 'Invalid amount in budget month' USING ERRCODE = '23514';
            END IF;
        END LOOP;
    END LOOP;
    NEW.created_at := clock_timestamp();
    RETURN NEW;
END $$;
"""


def upgrade():
    op.execute("""
        CREATE TABLE budget_plans (
            id INTEGER GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
            company_id INTEGER NOT NULL REFERENCES companies(id),
            actor_id INTEGER NOT NULL REFERENCES users(id),
            created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
            year INTEGER NOT NULL CONSTRAINT ck_budget_year CHECK (year BETWEEN 2000 AND 9998),
            scenario VARCHAR(60) NOT NULL CONSTRAINT ck_budget_scenario
                CHECK (scenario = btrim(scenario) AND length(scenario)>0),
            revision INTEGER NOT NULL CONSTRAINT ck_budget_revision CHECK (revision>0),
            replaces_id INTEGER, derived_from_id INTEGER,
            reason VARCHAR(240) CONSTRAINT ck_budget_reason CHECK (
                (revision=1 AND replaces_id IS NULL AND reason IS NULL) OR
                (revision>1 AND replaces_id IS NOT NULL AND reason IS NOT NULL AND length(btrim(reason))>=3)),
            request_key VARCHAR(100) NOT NULL CONSTRAINT ck_budget_key
                CHECK (request_key COLLATE "C" ~ '^[a-zA-Z0-9._:-]{8,100}$'),
            request_hash VARCHAR(64) NOT NULL CONSTRAINT ck_budget_hash CHECK (request_hash ~ '^[0-9a-f]{64}$'),
            payload JSONB NOT NULL CONSTRAINT ck_budget_payload CHECK (jsonb_typeof(payload)='object'),
            UNIQUE(company_id,id),
            UNIQUE(company_id,request_key),
            UNIQUE(company_id,year,scenario,revision),
            FOREIGN KEY (company_id,replaces_id) REFERENCES budget_plans(company_id,id),
            FOREIGN KEY (company_id,derived_from_id) REFERENCES budget_plans(company_id,id)
        )
    """)
    db = op.get_bind()
    schema = db.dialect.identifier_preparer.quote_identifier(db.scalar(sa.text("SELECT current_schema()")))
    op.execute(_GUARD.replace("__SCHEMA__", schema))
    op.execute("""CREATE TRIGGER budget_plans_insert BEFORE INSERT ON budget_plans
        FOR EACH ROW EXECUTE FUNCTION erp_budget_history()""")
    op.execute("""CREATE TRIGGER budget_plans_protect BEFORE UPDATE OR DELETE OR TRUNCATE ON budget_plans
        FOR EACH STATEMENT EXECUTE FUNCTION erp_budget_history()""")
    op.execute("REVOKE ALL ON TABLE budget_plans FROM PUBLIC, erp_user")
    op.execute("REVOKE ALL ON SEQUENCE budget_plans_id_seq FROM PUBLIC, erp_user")
    op.execute("REVOKE ALL ON FUNCTION erp_budget_history() FROM PUBLIC")
    op.execute("GRANT SELECT, INSERT ON TABLE budget_plans TO erp_user")


def downgrade():
    op.execute("LOCK TABLE budget_plans IN ACCESS EXCLUSIVE MODE")
    op.execute("""DO $$ BEGIN
        IF EXISTS (SELECT 1 FROM budget_plans) THEN
            RAISE EXCEPTION 'Cannot remove budget history' USING ERRCODE = '23514';
        END IF;
    END $$""")
    op.drop_table("budget_plans")
    op.execute("DROP FUNCTION erp_budget_history()")

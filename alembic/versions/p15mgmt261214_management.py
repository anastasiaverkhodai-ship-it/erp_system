"""Immutable management analysis. No changes to the general ledger or existing grants."""
import sqlalchemy as sa
from alembic import op


revision = "p15mgmt261214"
down_revision = "p14book261214"
branch_labels = None
depends_on = None

_COMMON = """
    id INTEGER GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    company_id INTEGER NOT NULL REFERENCES companies(id),
    actor_id INTEGER NOT NULL REFERENCES users(id),
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    revision INTEGER NOT NULL CONSTRAINT ck_mgmt_PREFIX_revision CHECK (revision > 0),
    reason VARCHAR(240) CONSTRAINT ck_mgmt_PREFIX_reason CHECK ((revision=1 AND reason IS NULL) OR
        (revision>1 AND reason IS NOT NULL AND length(btrim(reason))>=3)),
    request_key VARCHAR(100) NOT NULL CONSTRAINT ck_mgmt_PREFIX_request_key CHECK (request_key COLLATE "C" ~ '^[a-zA-Z0-9._:-]{8,100}$'),
    request_hash VARCHAR(64) NOT NULL CONSTRAINT ck_mgmt_PREFIX_request_hash CHECK (request_hash ~ '^[0-9a-f]{64}$'),
    UNIQUE(company_id, request_key),
"""

_GUARD = """
CREATE FUNCTION erp_management_history() RETURNS trigger
LANGUAGE plpgsql SET search_path = pg_catalog, __SCHEMA__, pg_temp AS $$
DECLARE
    needs text[] := ARRAY['journal_entries.read', 'reports.read'];
    latest integer;
BEGIN
    IF TG_OP <> 'INSERT' THEN
        RAISE EXCEPTION 'Immutable management history' USING ERRCODE = '23514';
    END IF;
    PERFORM 1 FROM companies WHERE id=NEW.company_id AND is_active
        AND chart_of_accounts_template='general_291' FOR UPDATE;
    IF NOT FOUND THEN
        RAISE EXCEPTION 'Invalid company for reporting' USING ERRCODE = '23514';
    END IF;
    IF TG_TABLE_NAME='management_centers' THEN
        needs := array_append(needs, 'companies.update');
        IF NEW.department_id IS NOT NULL THEN
            needs := array_append(needs,'employees.read');
            IF NEW.active AND NOT EXISTS (SELECT 1 FROM departments
                WHERE company_id=NEW.company_id AND id=NEW.department_id AND is_active) THEN
                RAISE EXCEPTION 'Department unavailable' USING ERRCODE = '23514';
            END IF;
        END IF;
        SELECT max(revision) INTO latest FROM management_centers
            WHERE company_id=NEW.company_id AND code=NEW.code;
    ELSE
        needs := array_append(needs,'journal_entries.approve');
        IF NEW.include_departments THEN
            needs := array_append(needs,'employees.read');
        END IF;
        IF NEW.payload->>'version' IS DISTINCT FROM 'management-v1'
            OR NEW.payload->'company_id' IS DISTINCT FROM to_jsonb(NEW.company_id)
            OR NEW.payload#>>'{input,start}' IS DISTINCT FROM to_char(NEW.period_start,'YYYY-MM-DD')
            OR NEW.payload#>>'{input,end}' IS DISTINCT FROM to_char(NEW.period_end,'YYYY-MM-DD')
            OR NEW.payload#>'{input,include_departments}' IS DISTINCT FROM to_jsonb(NEW.include_departments)
            OR NEW.payload->'complete' IS DISTINCT FROM 'true'::jsonb
            OR jsonb_typeof(NEW.payload->'lines') IS DISTINCT FROM 'array'
            OR jsonb_typeof(NEW.payload->'totals') IS DISTINCT FROM 'object'
            OR NEW.payload->'reconciled' IS DISTINCT FROM 'true'::jsonb THEN
            RAISE EXCEPTION 'Invalid management report' USING ERRCODE = '23514';
        END IF;
        -- The JSON is a historical copy. Validate ownership and exact cents while
        -- the source rows still belong to the same snapshot used for calculation.
        IF jsonb_array_length(NEW.payload->'lines') = 0 OR EXISTS (
            SELECT 1
            FROM jsonb_array_elements(NEW.payload->'lines') AS lines(item)
            LEFT JOIN journal_entries j ON j.company_id=NEW.company_id
              AND j.id=(item->>'journal_entry_id')::integer
              AND j.entry_date BETWEEN NEW.period_start AND NEW.period_end
              AND j.status IN ('posted','reversed') AND j.year_end_closing_id IS NULL
            LEFT JOIN journal_entry_lines l ON l.journal_entry_id=j.id
              AND l.id=(item->>'journal_line_id')::integer
            LEFT JOIN accounts a ON a.id=l.account_id AND a.company_id=NEW.company_id
            WHERE l.id IS NULL OR a.id IS NULL
               OR a.id IS DISTINCT FROM (item->>'account_id')::integer
               OR a.code IS DISTINCT FROM item->>'account_code'
               OR j.entry_date IS DISTINCT FROM (item->>'entry_date')::date
               OR l.debit IS DISTINCT FROM (item->>'debit')::numeric
               OR l.credit IS DISTINCT FROM (item->>'credit')::numeric
               OR (item->>'amount')::numeric IS DISTINCT FROM
                  CASE WHEN a.account_type='income' THEN l.credit-l.debit ELSE l.debit-l.credit END
               OR (item->>'amount')::numeric IS DISTINCT FROM (
                   SELECT sum((piece->>'amount')::numeric) FROM jsonb_array_elements(item->'parts') p(piece))
        ) OR EXISTS (
            SELECT 1
            FROM jsonb_array_elements(NEW.payload->'lines') AS lines(item)
            CROSS JOIN LATERAL jsonb_array_elements(item->'parts') AS parts(piece)
            LEFT JOIN management_centers c ON c.company_id=NEW.company_id
              AND c.id=(piece->>'center_id')::integer AND c.active
            WHERE c.id IS NULL OR EXISTS (SELECT 1 FROM management_centers newer
                WHERE newer.company_id=c.company_id AND newer.code=c.code AND newer.revision>c.revision)
        ) OR EXISTS (
            SELECT 1 FROM jsonb_array_elements(NEW.payload->'lines') AS lines(item)
            GROUP BY item->>'journal_line_id' HAVING count(*)>1
        ) THEN
            RAISE EXCEPTION 'Invalid management source or allocation' USING ERRCODE = '23514';
        END IF;
        SELECT max(revision) INTO latest FROM management_reports
            WHERE company_id=NEW.company_id AND period_start=NEW.period_start AND period_end=NEW.period_end;
    END IF;
    IF NOT EXISTS (
        SELECT 1 FROM user_companies m JOIN users u ON u.id=m.user_id AND u.is_active
        JOIN user_company_roles a ON a.user_id=m.user_id AND a.company_id=m.company_id AND a.is_active
        JOIN role_permissions rp ON rp.role_id=a.role_id JOIN permissions p ON p.id=rp.permission_id
        WHERE m.user_id=NEW.actor_id AND m.company_id=NEW.company_id AND p.name=ANY(needs)
        HAVING count(DISTINCT p.name)=cardinality(needs)
    ) THEN
        RAISE EXCEPTION 'Inactive or unauthorized actor' USING ERRCODE = '42501';
    END IF;
    IF NEW.revision <> coalesce(latest,0)+1 THEN
        RAISE EXCEPTION 'Stale management revision' USING ERRCODE = '23514';
    END IF;
    NEW.created_at := clock_timestamp();
    RETURN NEW;
END $$;
"""


def upgrade():
    op.execute("CREATE TABLE management_centers (" + _COMMON.replace("PREFIX", "center") + """
        code VARCHAR(32) NOT NULL CONSTRAINT ck_mgmt_center_code CHECK (code = btrim(code) AND length(code)>0),
        name VARCHAR(160) NOT NULL CONSTRAINT ck_mgmt_center_name CHECK (length(btrim(name))>0),
        kind VARCHAR(8) NOT NULL CONSTRAINT ck_mgmt_center_kind CHECK (kind IN ('cost','profit')),
        department_id INTEGER,
        active BOOLEAN NOT NULL,
        UNIQUE(company_id, code, revision),
        FOREIGN KEY(company_id, department_id) REFERENCES departments(company_id,id)
    )""")
    op.execute("CREATE TABLE management_reports (" + _COMMON.replace("PREFIX", "report") + """
        period_start DATE NOT NULL,
        period_end DATE NOT NULL,
        include_departments BOOLEAN NOT NULL,
        payload JSONB NOT NULL CONSTRAINT ck_mgmt_report_payload CHECK (jsonb_typeof(payload)='object'),
        digest VARCHAR(64) NOT NULL CONSTRAINT ck_mgmt_report_digest CHECK (digest ~ '^[0-9a-f]{64}$'),
        CONSTRAINT ck_mgmt_report_period CHECK (period_start <= period_end),
        UNIQUE(company_id, period_start, period_end, revision)
    )""")
    db = op.get_bind()
    schema = db.dialect.identifier_preparer.quote_identifier(db.scalar(sa.text("SELECT current_schema()")))
    op.execute(_GUARD.replace("__SCHEMA__", schema))
    for table in ("management_centers", "management_reports"):
        op.execute(f"""CREATE TRIGGER {table}_insert BEFORE INSERT ON {table}
            FOR EACH ROW EXECUTE FUNCTION erp_management_history()""")
        op.execute(f"""CREATE TRIGGER {table}_protect BEFORE UPDATE OR DELETE OR TRUNCATE ON {table}
            FOR EACH STATEMENT EXECUTE FUNCTION erp_management_history()""")
        op.execute(f"REVOKE ALL ON TABLE {table} FROM PUBLIC, erp_user")
        op.execute(f"REVOKE ALL ON SEQUENCE {table}_id_seq FROM PUBLIC, erp_user")
        op.execute(f"GRANT SELECT, INSERT ON TABLE {table} TO erp_user")
    op.execute("REVOKE ALL ON FUNCTION erp_management_history() FROM PUBLIC")


def downgrade():
    op.execute("LOCK TABLE management_centers, management_reports IN ACCESS EXCLUSIVE MODE")
    op.execute("""DO $$ BEGIN
        IF EXISTS (SELECT 1 FROM management_centers) OR EXISTS (SELECT 1 FROM management_reports) THEN
            RAISE EXCEPTION 'Cannot remove management history' USING ERRCODE = '23514';
        END IF;
    END $$""")
    op.drop_table("management_reports")
    op.drop_table("management_centers")
    op.execute("DROP FUNCTION erp_management_history()")

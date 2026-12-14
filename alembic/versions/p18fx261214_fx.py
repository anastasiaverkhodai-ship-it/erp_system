"""Persist the original foreign amount, official rate, UAH breakdown and linked journal."""
from alembic import op
import sqlalchemy as sa


revision = "p18fx261214"
down_revision = "p17cash261214"
branch_labels = None
depends_on = None


_GUARD = """
CREATE FUNCTION erp_fx_guard() RETURNS trigger LANGUAGE plpgsql
SET search_path = pg_catalog, __SCHEMA__, pg_temp AS $$
DECLARE
    needs text[] := ARRAY['journal_entries.read','reports.read','bank_accounts.read','counterparties.read',
                          'cash_desks.read','payments.read','journal_entries.create','journal_entries.approve'];
    orig fx_events%ROWTYPE;
    last_evt fx_events%ROWTYPE;
    j journal_entries%ROWTYPE;
    lines jsonb;
BEGIN
    IF TG_OP <> 'INSERT' THEN
        RAISE EXCEPTION 'Immutable FX history' USING ERRCODE='23514';
    END IF;
    IF NEW.kind='reverse' THEN needs:=array_append(needs,'journal_entries.reverse'); END IF;
    IF NEW.kind IN ('settle','sell','buy','match') THEN needs:=array_append(needs,'payments.manage'); END IF;
    IF NOT EXISTS (SELECT 1 FROM users u JOIN user_companies m ON m.user_id=u.id
        JOIN companies c ON c.id=m.company_id AND c.is_active AND c.chart_of_accounts_template='general_291'
        JOIN user_company_roles a ON a.user_id=u.id AND a.company_id=c.id AND a.is_active
        JOIN role_permissions rp ON rp.role_id=a.role_id JOIN permissions p ON rp.permission_id=p.id
        WHERE u.id=NEW.actor_id AND u.is_active AND c.id=NEW.company_id AND p.name=ANY(needs)
        HAVING count(DISTINCT p.name)=cardinality(needs)) THEN
        RAISE EXCEPTION 'Unauthorized FX operation' USING ERRCODE='42501';
    END IF;
    SELECT * INTO last_evt FROM fx_events WHERE company_id=NEW.company_id ORDER BY sequence_no DESC LIMIT 1;
    IF NEW.sequence_no <> coalesce(last_evt.sequence_no,0)+1 OR NEW.day<last_evt.day
       OR NEW.day<DATE '2024-11-05' OR NEW.day>(statement_timestamp() AT TIME ZONE 'Europe/Kyiv')::date
       OR NOT EXISTS (SELECT 1 FROM accounting_periods WHERE company_id=NEW.company_id
              AND NEW.day BETWEEN start_date AND end_date AND status='open' AND NOT is_locked) THEN
        RAISE EXCEPTION 'Invalid FX period or sequence' USING ERRCODE='23514';
    END IF;
    IF NEW.kind='reverse' THEN
        SELECT * INTO orig FROM fx_events f WHERE f.company_id=NEW.company_id AND f.kind<>'reverse'
            AND NOT EXISTS (SELECT 1 FROM fx_events r WHERE r.company_id=f.company_id AND r.reversal_of=f.id)
            ORDER BY sequence_no DESC LIMIT 1;
        IF orig.id IS DISTINCT FROM NEW.reversal_of OR orig.code<>NEW.code
           OR NEW.payload->'source' IS DISTINCT FROM orig.payload->'source'
           OR (orig.journal_id IS NULL)<>(NEW.journal_id IS NULL) THEN
            RAISE EXCEPTION 'Incorrect FX reversal' USING ERRCODE='23514';
        END IF;
        IF orig.kind IN ('settle','sell','buy','match') AND NOT EXISTS (
            SELECT 1 FROM user_company_roles a JOIN role_permissions rp ON rp.role_id=a.role_id
            JOIN permissions p ON p.id=rp.permission_id WHERE a.user_id=NEW.actor_id
              AND a.company_id=NEW.company_id AND a.is_active AND p.name='payments.manage') THEN
            RAISE EXCEPTION 'Unauthorized FX reversal' USING ERRCODE='42501';
        END IF;
    ELSIF NEW.kind='match' THEN
        SELECT * INTO orig FROM fx_events f WHERE f.company_id=NEW.company_id AND f.id=NEW.matched_event_id
            AND f.kind IN ('buy','sell') AND f.statement_line_id IS NULL AND f.code=NEW.code
            AND NOT EXISTS (SELECT 1 FROM fx_events r WHERE r.company_id=f.company_id AND r.reversal_of=f.id);
        IF NOT FOUND OR NEW.payload->'source' IS DISTINCT FROM orig.payload->'source'
           OR NEW.journal_id IS NOT NULL OR NEW.statement_line_id IS NULL
           OR EXISTS (SELECT 1 FROM fx_events m WHERE m.company_id=NEW.company_id
              AND m.matched_event_id=NEW.matched_event_id AND NOT EXISTS
              (SELECT 1 FROM fx_events r WHERE r.company_id=m.company_id AND r.reversal_of=m.id)) THEN
            RAISE EXCEPTION 'Invalid FX match' USING ERRCODE='23514';
        END IF;
    ELSIF NEW.payload#>>'{source,day}' IS DISTINCT FROM to_char(NEW.day,'YYYY-MM-DD')
       OR NEW.payload#>>'{source,code}' IS DISTINCT FROM NEW.code
       OR EXISTS (SELECT 1 FROM fx_events f WHERE f.company_id=NEW.company_id AND f.day=NEW.day
           AND f.code=NEW.code AND f.kind NOT IN ('reverse','match')
           AND f.payload#>>'{source,rate}' IS DISTINCT FROM NEW.payload#>>'{source,rate}') THEN
        RAISE EXCEPTION 'Inconsistent daily FX rate' USING ERRCODE='23514';
    END IF;
    IF (NEW.kind='opening')<>(NEW.opening_line_id IS NOT NULL) THEN
        RAISE EXCEPTION 'Invalid FX opening' USING ERRCODE='23514';
    END IF;
    IF NEW.kind='opening' AND (NEW.journal_id IS NOT NULL OR NOT EXISTS (
        SELECT 1 FROM journal_entry_lines l JOIN journal_entries j0 ON j0.id=l.journal_entry_id
         JOIN opening_balances o ON o.company_id=j0.company_id AND o.id=j0.opening_balance_id
            AND o.journal_entry_id=j0.id AND o.opening_date=j0.entry_date
         JOIN accounts a ON a.id=l.account_id AND a.company_id=j0.company_id
        WHERE l.id=NEW.opening_line_id AND j0.company_id=NEW.company_id AND j0.entry_date=NEW.day
          AND j0.status='posted' AND j0.reversal_of_id IS NULL
          AND (NEW.payload->>'opening_journal_id')::int=j0.id
          AND (NEW.payload->>'uah')::numeric=abs(l.debit-l.credit)
          AND (NEW.payload->>'uah')::numeric=round((NEW.payload->>'amount')::numeric *
                                           (NEW.payload#>>'{source,rate}')::numeric,2)
          AND ((a.code LIKE '312%' AND l.debit>0) OR (a.code='362' AND l.debit>0)
               OR (a.code='632' AND l.credit>0))
          AND NOT EXISTS (SELECT 1 FROM fx_events f WHERE f.company_id=NEW.company_id
            AND f.opening_line_id=l.id AND NOT EXISTS
              (SELECT 1 FROM fx_events r WHERE r.company_id=f.company_id AND r.reversal_of=f.id))
    )) THEN
        RAISE EXCEPTION 'Invalid FX opening balance line' USING ERRCODE='23514';
    END IF;
    IF (NEW.matched_event_id IS NOT NULL)<>(NEW.kind='match') THEN
        RAISE EXCEPTION 'Incorrect FX target' USING ERRCODE='23514';
    END IF;
    IF NEW.statement_line_id IS NOT NULL THEN
        IF NEW.kind NOT IN ('buy','sell','match') OR NOT EXISTS (
            SELECT 1 FROM bank_statement_lines s
            WHERE s.company_id=NEW.company_id AND s.id=NEW.statement_line_id AND s.currency_code='UAH'
              AND s.transaction_date=CASE WHEN NEW.kind='match' THEN orig.day ELSE NEW.day END
              AND s.bank_account_id=(CASE WHEN NEW.kind='match' THEN orig.payload ELSE NEW.payload END->>'uah_bank_id')::int
              AND s.amount=(CASE WHEN NEW.kind='match' THEN orig.payload ELSE NEW.payload END->>'actual_uah')::numeric
                   * CASE WHEN NEW.kind='buy' OR (NEW.kind='match' AND orig.kind='buy') THEN -1 ELSE 1 END
              AND NOT EXISTS (SELECT 1 FROM bank_statement_reconciliation_active_links l
                               WHERE l.company_id=s.company_id AND l.bank_statement_line_id=s.id)
              AND NOT EXISTS (SELECT 1 FROM payroll_recipient_remittances r
                               WHERE r.company_id=s.company_id AND r.bank_statement_line_id=s.id)
              AND NOT EXISTS (SELECT 1 FROM fx_events f WHERE f.company_id=s.company_id AND f.statement_line_id=s.id
                AND NOT EXISTS (SELECT 1 FROM fx_events r WHERE r.company_id=f.company_id AND r.reversal_of=f.id))
        ) THEN
            RAISE EXCEPTION 'Conflicting FX statement line' USING ERRCODE='23514';
        END IF;
    END IF;
    IF NEW.journal_id IS NOT NULL THEN
        SELECT * INTO j FROM journal_entries WHERE id=NEW.journal_id AND company_id=NEW.company_id;
        IF NOT FOUND OR j.status<>'posted' OR j.posted_at IS NULL OR j.entry_date<>NEW.day OR
           j.created_by<>NEW.actor_id OR j.reversal_of_id IS DISTINCT FROM orig.journal_id
           OR (NEW.kind<>'reverse' AND j.description IS DISTINCT FROM 'FX ' || NEW.request_key) THEN
            RAISE EXCEPTION 'Invalid FX journal' USING ERRCODE='23514';
        END IF;
        SELECT jsonb_agg(jsonb_build_object('account',a.code,'account_id',a.id,
                        'debit',l.debit::text,'credit',l.credit::text) ORDER BY l.line_no)
        INTO lines FROM journal_entry_lines l JOIN accounts a ON l.account_id=a.id
           WHERE l.journal_entry_id=j.id AND a.company_id=j.company_id;
        IF NEW.payload->'lines' IS DISTINCT FROM lines OR jsonb_array_length(lines)<2 THEN
            RAISE EXCEPTION 'FX journal lines disagree' USING ERRCODE='23514';
        END IF;
    ELSIF NEW.kind NOT IN ('revalue','reverse','match','opening') OR NEW.payload->'lines' IS DISTINCT FROM '[]'::jsonb THEN
        RAISE EXCEPTION 'Missing FX journal' USING ERRCODE='23514';
    END IF;
    NEW.created_at:=clock_timestamp();
    RETURN NEW;
END $$;
"""

_REVERSAL = """
CREATE FUNCTION erp_fx_reversal() RETURNS trigger LANGUAGE plpgsql SECURITY DEFINER
SET search_path = pg_catalog, __SCHEMA__, pg_temp AS $$
BEGIN
    IF EXISTS (SELECT 1 FROM fx_events e WHERE e.company_id=NEW.company_id AND
               (e.journal_id=NEW.id OR (e.kind='opening' AND (e.payload->>'opening_journal_id')::int=NEW.id))
               AND NOT EXISTS (SELECT 1 FROM fx_events r WHERE r.company_id=e.company_id AND r.reversal_of=e.id)) THEN
        RAISE EXCEPTION 'Reverse FX through the FX register' USING ERRCODE='23514';
    END IF;
    RETURN NULL;
END $$;
"""


# Repeated reads must not spend an amount already reserved by another writer,
# even when that writer committed after this transaction took its snapshot.
_FENCE = """
CREATE FUNCTION erp_fx_fence() RETURNS trigger LANGUAGE plpgsql SECURITY DEFINER
SET search_path = pg_catalog, __SCHEMA__, pg_temp AS $$
BEGIN
    INSERT INTO fx_company_fences(company_id) VALUES(NEW.company_id)
        ON CONFLICT(company_id) DO UPDATE SET company_id=excluded.company_id;
    IF TG_TABLE_NAME IN ('bank_statement_reconciliation_active_links','payroll_recipient_remittances') THEN
        IF EXISTS (SELECT 1 FROM fx_events f WHERE f.company_id=NEW.company_id
              AND f.statement_line_id=NEW.bank_statement_line_id AND NOT EXISTS
              (SELECT 1 FROM fx_events r WHERE r.company_id=f.company_id AND r.reversal_of=f.id)) THEN
            RAISE EXCEPTION 'Statement already used by FX' USING ERRCODE='23514';
        END IF;
    END IF;
    RETURN NEW;
END $$;
"""

_FENCED = ("treasury_events", "fx_events", "bank_statement_reconciliation_active_links",
           "payroll_recipient_remittances")


def upgrade():
    op.execute("""
        CREATE TABLE fx_events (
            id INTEGER GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
            company_id INTEGER NOT NULL REFERENCES companies(id),
            sequence_no INTEGER NOT NULL CONSTRAINT ck_fx_sequence CHECK (sequence_no>0),
            actor_id INTEGER NOT NULL REFERENCES users(id),
            day DATE NOT NULL, code VARCHAR(3) NOT NULL CONSTRAINT ck_fx_code CHECK (code IN ('USD','EUR')),
            kind VARCHAR(12) NOT NULL CONSTRAINT ck_fx_kind CHECK (kind IN ('receivable','payable','settle','buy','sell','revalue','reverse','match','opening')),
            request_key VARCHAR(100) NOT NULL CONSTRAINT ck_fx_key CHECK (request_key COLLATE "C" ~ '^[A-Za-z0-9._:-]{8,100}$'),
            request_hash VARCHAR(64) NOT NULL CONSTRAINT ck_fx_hash CHECK (request_hash ~ '^[0-9a-f]{64}$'),
            opening_line_id INTEGER REFERENCES journal_entry_lines(id),
            journal_id INTEGER, reversal_of INTEGER, statement_line_id INTEGER, matched_event_id INTEGER,
            payload JSONB NOT NULL, created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
            UNIQUE(company_id,id), UNIQUE(company_id,sequence_no), UNIQUE(company_id,request_key),
            UNIQUE(company_id,journal_id), UNIQUE(company_id,reversal_of),
            FOREIGN KEY (company_id,statement_line_id) REFERENCES bank_statement_lines(company_id,id),
            FOREIGN KEY (company_id,matched_event_id) REFERENCES fx_events(company_id,id),
            FOREIGN KEY (company_id,journal_id) REFERENCES journal_entries(company_id,id),
            FOREIGN KEY (company_id,reversal_of) REFERENCES fx_events(company_id,id),
            CONSTRAINT ck_fx_reversal CHECK ((kind='reverse')=(reversal_of IS NOT NULL)),
            CONSTRAINT ck_fx_payload CHECK ((jsonb_typeof(payload->'lines')='array'
              AND jsonb_typeof(payload->'moves')='array'
              AND length(btrim(payload->>'reference')) BETWEEN 3 AND 120
              AND payload#>>'{source,sha256}' ~ '^[0-9a-f]{64}$'
              AND (payload#>>'{source,rate}')::numeric > 0) IS TRUE)
        )
    """)
    db = op.get_bind()
    schema = db.dialect.identifier_preparer.quote_identifier(db.scalar(sa.text("SELECT current_schema()")))
    op.execute("CREATE TABLE fx_company_fences(company_id INTEGER PRIMARY KEY)")
    op.execute("REVOKE ALL ON fx_company_fences FROM PUBLIC, erp_user")
    for statement in (_GUARD, _REVERSAL, _FENCE):
        op.execute(statement.replace("__SCHEMA__", schema))
    op.execute("REVOKE ALL ON FUNCTION erp_fx_guard(), erp_fx_reversal(), erp_fx_fence() FROM PUBLIC")
    for table in _FENCED:
        op.execute(f"CREATE TRIGGER fx_fence BEFORE INSERT ON {table} FOR EACH ROW EXECUTE FUNCTION erp_fx_fence()")
    op.execute("""CREATE TRIGGER fx_insert BEFORE INSERT ON fx_events
        FOR EACH ROW EXECUTE FUNCTION erp_fx_guard()""")
    op.execute("""CREATE TRIGGER fx_protect BEFORE UPDATE OR DELETE OR TRUNCATE ON fx_events
        FOR EACH STATEMENT EXECUTE FUNCTION erp_fx_guard()""")
    op.execute("""CREATE CONSTRAINT TRIGGER fx_reversal AFTER UPDATE ON journal_entries
        DEFERRABLE INITIALLY DEFERRED FOR EACH ROW WHEN (NEW.status='reversed' AND OLD.status<>'reversed')
        EXECUTE FUNCTION erp_fx_reversal()""")
    op.execute("REVOKE ALL ON TABLE fx_events FROM PUBLIC, erp_user")
    op.execute("REVOKE ALL ON SEQUENCE fx_events_id_seq FROM PUBLIC, erp_user")
    op.execute("GRANT SELECT, INSERT ON TABLE fx_events TO erp_user")


def downgrade():
    op.execute("LOCK TABLE fx_events IN ACCESS EXCLUSIVE MODE")
    op.execute("""DO $$ BEGIN
        IF EXISTS (SELECT 1 FROM fx_events) THEN
            RAISE EXCEPTION 'Cannot remove FX history' USING ERRCODE='23514';
        END IF;
    END $$""")
    op.execute("DROP TRIGGER fx_reversal ON journal_entries")
    for table in _FENCED:
        op.execute(f"DROP TRIGGER fx_fence ON {table}")
    op.execute("DROP FUNCTION erp_fx_fence()")
    op.drop_table("fx_company_fences")
    op.drop_table("fx_events")
    op.execute("DROP FUNCTION erp_fx_guard(), erp_fx_reversal()")

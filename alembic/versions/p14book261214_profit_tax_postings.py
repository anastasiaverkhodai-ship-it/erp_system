"""Link ordinary open-period profit tax accruals to immutable draft revisions."""
from alembic import op
import sqlalchemy as sa


revision = "p14book261214"
down_revision = "p14profit261214"
branch_labels = None
depends_on = None

_GUARD = """
CREATE FUNCTION erp_profit_tax_posting() RETURNS trigger
LANGUAGE plpgsql SET search_path = pg_catalog, __SCHEMA__, pg_temp AS $$
DECLARE
    d profit_tax_drafts%ROWTYPE;
    prior integer;
    amount numeric;
    perms text[] := ARRAY['journal_entries.read','journal_entries.create','journal_entries.approve'];
BEGIN
    IF TG_OP <> 'INSERT' THEN
        RAISE EXCEPTION 'Immutable profit tax posting' USING ERRCODE='23514';
    END IF;
    PERFORM 1 FROM companies WHERE id=NEW.company_id AND is_active
        AND chart_of_accounts_template='general_291' FOR UPDATE;
    IF NOT FOUND THEN
        RAISE EXCEPTION 'Inactive company' USING ERRCODE='23514';
    END IF;
    SELECT * INTO d FROM profit_tax_drafts WHERE company_id=NEW.company_id AND id=NEW.draft_id;
    IF d.id IS NULL OR d.period_end > CURRENT_DATE
       OR d.payload->>'rules' IS DISTINCT FROM 'UA-standard-2026-v2'
       OR d.payload#>'{ri,complete}' IS DISTINCT FROM 'true'::jsonb
       OR coalesce(d.payload#>>'{indicators,19}','') !~ '^-?[0-9]{1,16}$'
       OR EXISTS (SELECT 1 FROM profit_tax_postings p JOIN profit_tax_drafts t ON p.draft_id=t.id
                  WHERE p.company_id=d.company_id AND t.period_end>d.period_end)
       OR EXISTS (SELECT 1 FROM profit_tax_drafts WHERE company_id=NEW.company_id
                  AND period_end=d.period_end AND revision>d.revision)
       OR d.profile_id IS DISTINCT FROM (SELECT id FROM profit_tax_profiles
                  WHERE company_id=NEW.company_id AND tax_year=d.tax_year ORDER BY revision DESC LIMIT 1)
    THEN
        RAISE EXCEPTION 'Stale profit tax posting' USING ERRCODE='23514';
    END IF;
    PERFORM 1 FROM accounting_periods WHERE company_id=NEW.company_id AND end_date=d.period_end
        AND status='open' AND NOT is_locked FOR UPDATE;
    IF NOT FOUND THEN
        RAISE EXCEPTION 'No open month' USING ERRCODE='23514';
    END IF;
    SELECT p.journal_id INTO prior FROM profit_tax_postings p
        JOIN profit_tax_drafts t ON p.draft_id=t.id AND p.company_id=t.company_id
        WHERE p.company_id=d.company_id AND t.period_end=d.period_end ORDER BY t.revision DESC LIMIT 1;
    IF prior IS NOT NULL THEN
        perms := array_append(perms,'journal_entries.reverse');
    END IF;
    IF NOT EXISTS (
        SELECT 1 FROM user_companies m JOIN users u ON u.id=m.user_id AND u.is_active
        JOIN user_company_roles a ON a.user_id=m.user_id AND a.company_id=m.company_id AND a.is_active
        JOIN role_permissions rp ON rp.role_id=a.role_id JOIN permissions p ON p.id=rp.permission_id
        WHERE m.user_id=NEW.actor_id AND m.company_id=NEW.company_id AND p.name=ANY(perms)
        HAVING count(DISTINCT p.name)=cardinality(perms)
    ) THEN
        RAISE EXCEPTION 'Inactive or unauthorized actor' USING ERRCODE='42501';
    END IF;
    IF (prior IS NULL) <> (NEW.reversal_id IS NULL) OR
       (prior IS NOT NULL AND NOT EXISTS (
           SELECT 1 FROM journal_entries r JOIN journal_entries j ON j.id=r.reversal_of_id
           WHERE r.id=NEW.reversal_id AND r.company_id=d.company_id AND r.status='posted'
             AND r.created_by=NEW.actor_id AND r.entry_date=d.period_end AND j.id=prior
             AND j.company_id=d.company_id AND j.status='reversed' AND j.reversed_by=NEW.actor_id
             AND r.posted_at IS NOT NULL AND j.entry_date=d.period_end
             AND (SELECT count(*) FROM journal_entry_lines WHERE journal_entry_id=r.id)=2
             AND (SELECT count(*) FROM journal_entry_lines a JOIN journal_entry_lines b
                    ON a.account_id=b.account_id AND a.line_no=b.line_no AND a.debit=b.credit AND a.credit=b.debit
                    WHERE a.journal_entry_id=j.id AND b.journal_entry_id=r.id)=2
       )) THEN
        RAISE EXCEPTION 'Incorrect profit tax reversal' USING ERRCODE='23514';
    END IF;
    amount := (d.payload#>>'{indicators,19}')::numeric;
    IF amount IS NULL OR (amount=0) <> (NEW.journal_id IS NULL) OR
       (amount<>0 AND NOT EXISTS (
            SELECT 1 FROM journal_entries j
            JOIN journal_entry_lines l ON l.journal_entry_id=j.id
            JOIN accounts a ON a.id=l.account_id AND a.company_id=j.company_id
            WHERE j.id=NEW.journal_id AND j.company_id=d.company_id AND j.entry_date=d.period_end
              AND j.status='posted' AND j.posted_at IS NOT NULL AND j.reversal_of_id IS NULL
              AND j.created_by=NEW.actor_id AND j.description='ERP profit tax #' || d.id::text || ' ' || d.digest
            HAVING count(*)=2 AND count(*) FILTER (WHERE a.code='98' AND l.debit-l.credit=amount)=1
               AND count(*) FILTER (WHERE a.code='641' AND l.credit-l.debit=amount)=1
       )) THEN
        RAISE EXCEPTION 'Incorrect profit tax amounts' USING ERRCODE='23514';
    END IF;
    NEW.created_at := clock_timestamp();
    RETURN NEW;
END $$;
"""


# Only read the immutable link, including for a caller without reporting rights.
# Do not intercept ordinary journals. Reversals flush before the replacement link.
_REVERSAL = """
CREATE FUNCTION erp_profit_tax_reversal() RETURNS trigger
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, __SCHEMA__, pg_temp AS $$
BEGIN
    IF EXISTS (SELECT 1 FROM profit_tax_postings p WHERE p.company_id=NEW.company_id
              AND (p.journal_id=NEW.id OR p.reversal_id=NEW.id))
       AND NOT EXISTS (
           SELECT 1 FROM journal_entries r JOIN profit_tax_postings p
             ON p.reversal_id=r.id AND p.company_id=r.company_id
           WHERE r.reversal_of_id=NEW.id AND r.company_id=NEW.company_id AND r.status='posted'
       ) THEN
        RAISE EXCEPTION 'Use the tax revision to reverse a linked accrual' USING ERRCODE='23514';
    END IF;
    RETURN NULL;
END $$;
"""


def upgrade():
    op.execute("""
        CREATE TABLE profit_tax_postings (
            id INTEGER GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
            company_id INTEGER NOT NULL,
            draft_id INTEGER NOT NULL UNIQUE,
            journal_id INTEGER UNIQUE,
            reversal_id INTEGER UNIQUE,
            actor_id INTEGER NOT NULL REFERENCES users(id),
            source VARCHAR(240) NOT NULL CONSTRAINT ck_profit_post_source CHECK(length(btrim(source))>=3),
            request_key VARCHAR(100) NOT NULL CONSTRAINT ck_profit_post_key
                CHECK(request_key COLLATE "C" ~ '^[A-Za-z0-9._:-]{8,100}$'),
            request_hash VARCHAR(64) NOT NULL CONSTRAINT ck_profit_post_hash CHECK(request_hash ~ '^[0-9a-f]{64}$'),
            created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
            CONSTRAINT ck_profit_post_effect CHECK(journal_id IS NOT NULL OR reversal_id IS NOT NULL),
            UNIQUE(company_id,request_key),
            FOREIGN KEY(company_id,draft_id) REFERENCES profit_tax_drafts(company_id,id),
            FOREIGN KEY(company_id,journal_id) REFERENCES journal_entries(company_id,id),
            FOREIGN KEY(company_id,reversal_id) REFERENCES journal_entries(company_id,id)
        )
    """)
    db = op.get_bind()
    schema = db.dialect.identifier_preparer.quote_identifier(db.scalar(sa.text("SELECT current_schema()")))
    op.execute(_GUARD.replace("__SCHEMA__", schema))
    op.execute(_REVERSAL.replace("__SCHEMA__", schema))
    op.execute("REVOKE ALL ON FUNCTION erp_profit_tax_reversal() FROM PUBLIC")
    op.execute("""CREATE CONSTRAINT TRIGGER profit_tax_reversal_guard AFTER UPDATE OF status
        ON journal_entries DEFERRABLE INITIALLY DEFERRED FOR EACH ROW
        WHEN (OLD.status='posted' AND NEW.status='reversed')
        EXECUTE FUNCTION erp_profit_tax_reversal()""")
    op.execute("""CREATE TRIGGER profit_tax_post_insert BEFORE INSERT ON profit_tax_postings
        FOR EACH ROW EXECUTE FUNCTION erp_profit_tax_posting()""")
    op.execute("""CREATE TRIGGER profit_tax_post_protect BEFORE UPDATE OR DELETE OR TRUNCATE
        ON profit_tax_postings FOR EACH STATEMENT EXECUTE FUNCTION erp_profit_tax_posting()""")
    op.execute("REVOKE ALL ON TABLE profit_tax_postings FROM PUBLIC, erp_user")
    op.execute("REVOKE ALL ON SEQUENCE profit_tax_postings_id_seq FROM PUBLIC, erp_user")
    op.execute("GRANT SELECT, INSERT ON TABLE profit_tax_postings TO erp_user")
    op.execute("REVOKE ALL ON FUNCTION erp_profit_tax_posting() FROM PUBLIC")


def downgrade():
    op.execute("LOCK TABLE profit_tax_postings IN ACCESS EXCLUSIVE MODE")
    op.execute("""DO $$ BEGIN
        IF EXISTS(SELECT 1 FROM profit_tax_postings) THEN
            RAISE EXCEPTION 'Cannot remove profit tax posting history' USING ERRCODE='23514';
        END IF;
    END $$""")
    op.execute("DROP TRIGGER profit_tax_reversal_guard ON journal_entries")
    op.execute("DROP FUNCTION erp_profit_tax_reversal()")
    op.drop_table("profit_tax_postings")
    op.execute("DROP FUNCTION erp_profit_tax_posting()")

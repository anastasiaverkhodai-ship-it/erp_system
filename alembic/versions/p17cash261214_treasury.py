"""An internal treasury decision trail. Keep the existing payment and GL lifecycle."""
from alembic import op
import sqlalchemy as sa


revision = "p17cash261214"
down_revision = "p16bud261214"
branch_labels = None
depends_on = None


_GUARD = """
CREATE FUNCTION erp_treasury_guard() RETURNS trigger
LANGUAGE plpgsql SET search_path = pg_catalog, __SCHEMA__, pg_temp AS $$
DECLARE
    p payments%ROWTYPE;
    prior treasury_events%ROWTYPE;
    needs text[] := ARRAY['journal_entries.read','reports.read','payments.read','counterparties.read',
                         'bank_accounts.read','cash_desks.read','payments.manage'];
    today date := (statement_timestamp() AT TIME ZONE 'Europe/Kyiv')::date;
    account_ref int;
BEGIN
    IF TG_OP <> 'INSERT' THEN
        RAISE EXCEPTION 'Immutable treasury history' USING ERRCODE = '23514';
    END IF;
    IF NOT EXISTS (SELECT 1 FROM companies WHERE id=NEW.company_id AND is_active
                   AND chart_of_accounts_template='general_291') THEN
        RAISE EXCEPTION 'Inactive company or unsupported chart' USING ERRCODE = '23514';
    END IF;
    IF NEW.action IN ('approve','reject') THEN
        needs := array_append(needs, 'journal_entries.approve');
    END IF;
    IF NOT EXISTS (
        SELECT 1 FROM user_companies m JOIN users u ON u.id=m.user_id AND u.is_active
        JOIN user_company_roles a ON a.user_id=m.user_id AND a.company_id=m.company_id AND a.is_active
        JOIN role_permissions rp ON rp.role_id=a.role_id JOIN permissions perm ON perm.id=rp.permission_id
        WHERE m.user_id=NEW.actor_id AND m.company_id=NEW.company_id AND perm.name=ANY(needs)
        HAVING count(DISTINCT perm.name)=cardinality(needs)
    ) THEN
        RAISE EXCEPTION 'Unauthorized treasury actor' USING ERRCODE = '42501';
    END IF;
    SELECT * INTO p FROM payments WHERE company_id=NEW.company_id AND id=NEW.payment_id FOR UPDATE;
    IF NOT FOUND OR p.currency_code <> 'UAH' OR num_nonnulls(p.bank_account_id,p.cash_desk_id) <> 1 THEN
        RAISE EXCEPTION 'Invalid treasury payment' USING ERRCODE = '23514';
    END IF;
    -- The unique company sequence rejects competing decisions on stale snapshots.
    IF NEW.sequence_no <> (SELECT coalesce(max(sequence_no),0)+1 FROM treasury_events
                           WHERE company_id=NEW.company_id) THEN
        RAISE EXCEPTION 'Stale treasury snapshot' USING ERRCODE = '23514';
    END IF;
    SELECT * INTO prior FROM treasury_events WHERE company_id=NEW.company_id AND payment_id=p.id
        ORDER BY sequence_no DESC LIMIT 1;
    IF NEW.action='reconcile' THEN
        IF p.status<>'confirmed' OR p.bank_account_id IS NULL OR NOT EXISTS (
            SELECT 1 FROM bank_statement_reconciliation_active_links l
            JOIN bank_statement_reconciliations r ON r.company_id=l.company_id AND r.id=l.reconciliation_id
            WHERE l.company_id=p.company_id AND l.payment_id=p.id AND r.payment_id=p.id
              AND r.id=NEW.reconciliation_id AND r.created_by=NEW.actor_id AND r.reversal_of_id IS NULL
        ) THEN
            RAISE EXCEPTION 'Invalid treasury reconciliation' USING ERRCODE = '23514';
        END IF;
    ELSIF p.status <> 'draft' OR NOT coalesce(CASE NEW.action
        WHEN 'expect' THEN prior.id IS NULL AND p.direction='incoming' AND p.created_by=NEW.actor_id
        WHEN 'submit' THEN prior.id IS NULL AND p.direction='outgoing' AND p.created_by=NEW.actor_id
        WHEN 'approve' THEN prior.action='submit' AND p.created_by<>NEW.actor_id
        WHEN 'reject' THEN prior.action='submit' AND p.created_by<>NEW.actor_id
        WHEN 'withdraw' THEN prior.action IN ('submit','approve','expect') AND p.created_by=NEW.actor_id
        WHEN 'confirm' THEN prior.action IN ('approve','expect') AND p.payment_date=today
        ELSE false END, false) OR (NEW.action IN ('submit','approve','expect') AND p.payment_date < today) THEN
        RAISE EXCEPTION 'Invalid treasury transition' USING ERRCODE = '23514';
    END IF;
    IF NEW.action NOT IN ('withdraw','reject','reconcile') THEN
        IF p.bank_account_id IS NOT NULL THEN
            SELECT accounting_account_id INTO account_ref FROM bank_accounts
              WHERE company_id=p.company_id AND id=p.bank_account_id AND is_active AND currency_code='UAH' FOR SHARE;
        ELSE
            SELECT accounting_account_id INTO account_ref FROM cash_desks
              WHERE company_id=p.company_id AND id=p.cash_desk_id AND is_active AND currency_code='UAH' FOR SHARE;
        END IF;
        IF account_ref IS NULL OR account_ref IS DISTINCT FROM NEW.source_account_id OR
           (prior.id IS NOT NULL AND prior.source_account_id<>account_ref) THEN
            RAISE EXCEPTION 'Money source changed' USING ERRCODE = '23514';
        END IF;
    ELSIF NEW.source_account_id IS DISTINCT FROM prior.source_account_id THEN
        RAISE EXCEPTION 'Unexpected money source' USING ERRCODE = '23514';
    END IF;
    NEW.created_at := clock_timestamp();
    RETURN NEW;
END $$;
"""

_PAYMENT = """
CREATE FUNCTION erp_treasury_payment_guard() RETURNS trigger
LANGUAGE plpgsql SET search_path = pg_catalog, __SCHEMA__, pg_temp AS $$
DECLARE
    step text;
BEGIN
    SELECT action INTO step FROM treasury_events
        WHERE company_id=OLD.company_id AND payment_id=OLD.id ORDER BY sequence_no DESC LIMIT 1;
    IF NOT FOUND THEN RETURN NEW; END IF;
    IF OLD.status='confirmed' AND NEW.status='cancelled' AND EXISTS (
        SELECT 1 FROM bank_statement_reconciliation_active_links
        WHERE company_id=OLD.company_id AND payment_id=OLD.id
    ) THEN
        RAISE EXCEPTION 'Reverse the active reconciliation before cancellation' USING ERRCODE='P1718';
    END IF;
    IF ROW(NEW.company_id,NEW.id,NEW.number,NEW.amount,NEW.currency_code,NEW.direction,NEW.payment_date,
           NEW.bank_account_id,NEW.cash_desk_id,NEW.created_by,NEW.counterparty_id,NEW.contract_id,
           NEW.description,NEW.external_reference)
       IS DISTINCT FROM
       ROW(OLD.company_id,OLD.id,OLD.number,OLD.amount,OLD.currency_code,OLD.direction,OLD.payment_date,
           OLD.bank_account_id,OLD.cash_desk_id,OLD.created_by,OLD.counterparty_id,OLD.contract_id,
           OLD.description,OLD.external_reference)
       OR (OLD.status='draft' AND NEW.status<>OLD.status AND NOT (
          (NEW.status='confirmed' AND step='confirm') OR
          (NEW.status='cancelled' AND step IN ('withdraw','reject'))))
       OR (OLD.status='cancelled' AND NEW.status<>OLD.status)
       OR (OLD.status='confirmed' AND NEW.status='draft') THEN
        RAISE EXCEPTION 'Use the treasury workflow for this payment' USING ERRCODE='P1717';
    END IF;
    RETURN NEW;
END $$;
"""

_EFFECT = """
CREATE FUNCTION erp_treasury_effect() RETURNS trigger
LANGUAGE plpgsql SET search_path = pg_catalog, __SCHEMA__, pg_temp AS $$
BEGIN
    IF NEW.action='confirm' AND NOT EXISTS (
        SELECT 1 FROM payments p JOIN journal_entries j ON j.company_id=p.company_id AND j.payment_id=p.id
        WHERE p.company_id=NEW.company_id AND p.id=NEW.payment_id AND p.status='confirmed'
          AND j.entry_date=p.payment_date AND j.status='posted' AND j.reversal_of_id IS NULL
    ) OR NEW.action IN ('withdraw','reject') AND NOT EXISTS (
        SELECT 1 FROM payments p WHERE p.company_id=NEW.company_id AND p.id=NEW.payment_id
        AND p.status='cancelled' AND p.cancelled_by=NEW.actor_id
    ) THEN
        RAISE EXCEPTION 'Treasury event without corresponding payment effect' USING ERRCODE='23514';
    END IF;
    RETURN NULL;
END $$;
"""


def upgrade():
    op.execute("""
        CREATE TABLE treasury_events (
            id INTEGER GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
            company_id INTEGER NOT NULL REFERENCES companies(id),
            sequence_no INTEGER NOT NULL CONSTRAINT ck_treasury_sequence CHECK (sequence_no>0),
            payment_id INTEGER NOT NULL, reconciliation_id INTEGER, source_account_id INTEGER,
            actor_id INTEGER NOT NULL REFERENCES users(id),
            created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
            action VARCHAR(12) NOT NULL CONSTRAINT ck_treasury_action CHECK
                (action IN ('expect','submit','approve','reject','withdraw','confirm','reconcile')),
            reason VARCHAR(240) CONSTRAINT ck_treasury_reason CHECK (
                (action IN ('reject','withdraw') AND reason IS NOT NULL AND length(btrim(reason))>=3)
                OR (action NOT IN ('reject','withdraw') AND reason IS NULL)),
            request_key VARCHAR(100) NOT NULL CONSTRAINT ck_treasury_key
                CHECK (request_key COLLATE "C" ~ '^[a-zA-Z0-9._:-]{8,100}$'),
            request_hash VARCHAR(64) NOT NULL CONSTRAINT ck_treasury_hash CHECK (request_hash ~ '^[0-9a-f]{64}$'),
            CONSTRAINT ck_treasury_match CHECK ((action='reconcile') = (reconciliation_id IS NOT NULL)),
            UNIQUE(company_id,sequence_no), UNIQUE(company_id,request_key), UNIQUE(company_id,reconciliation_id),
            FOREIGN KEY (company_id,payment_id) REFERENCES payments(company_id,id),
            FOREIGN KEY (company_id,source_account_id) REFERENCES accounts(company_id,id),
            FOREIGN KEY (company_id,reconciliation_id) REFERENCES bank_statement_reconciliations(company_id,id)
        )
    """)
    op.create_index("ix_treasury_payment", "treasury_events", ["company_id", "payment_id", "sequence_no"])
    db = op.get_bind()
    schema = db.dialect.identifier_preparer.quote_identifier(db.scalar(sa.text("SELECT current_schema()")))
    for statement in (_GUARD, _PAYMENT, _EFFECT):
        op.execute(statement.replace("__SCHEMA__", schema))
    op.execute("""CREATE TRIGGER treasury_insert BEFORE INSERT ON treasury_events
        FOR EACH ROW EXECUTE FUNCTION erp_treasury_guard()""")
    op.execute("""CREATE TRIGGER treasury_protect BEFORE UPDATE OR DELETE OR TRUNCATE ON treasury_events
        FOR EACH STATEMENT EXECUTE FUNCTION erp_treasury_guard()""")
    op.execute("""CREATE TRIGGER treasury_payment BEFORE UPDATE ON payments
        FOR EACH ROW EXECUTE FUNCTION erp_treasury_payment_guard()""")
    op.execute("""CREATE CONSTRAINT TRIGGER treasury_effect AFTER INSERT ON treasury_events
        DEFERRABLE INITIALLY DEFERRED FOR EACH ROW EXECUTE FUNCTION erp_treasury_effect()""")
    op.execute("REVOKE ALL ON TABLE treasury_events FROM PUBLIC, erp_user")
    op.execute("REVOKE ALL ON SEQUENCE treasury_events_id_seq FROM PUBLIC, erp_user")
    for name in ("guard", "payment_guard", "effect"):
        op.execute(f"REVOKE ALL ON FUNCTION erp_treasury_{name}() FROM PUBLIC")
    op.execute("GRANT SELECT, INSERT ON TABLE treasury_events TO erp_user")


def downgrade():
    op.execute("LOCK TABLE treasury_events IN ACCESS EXCLUSIVE MODE")
    op.execute("""DO $$ BEGIN
        IF EXISTS (SELECT 1 FROM treasury_events) THEN
            RAISE EXCEPTION 'Cannot remove treasury history' USING ERRCODE = '23514';
        END IF;
    END $$""")
    op.execute("DROP TRIGGER treasury_payment ON payments")
    op.drop_table("treasury_events")
    for name in ("guard", "payment_guard", "effect"):
        op.execute(f"DROP FUNCTION erp_treasury_{name}()")

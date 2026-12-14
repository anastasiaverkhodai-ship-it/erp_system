"""Preserve original integration files and every change of delivery state."""
from alembic import op
import sqlalchemy as sa

revision = "p21ex261214"
down_revision = "p20ctl261214"
branch_labels = None
depends_on = None

_GUARD = """
CREATE FUNCTION erp_exchange_guard() RETURNS trigger LANGUAGE plpgsql SECURITY DEFINER
SET search_path = pg_catalog, __SCHEMA__, pg_temp AS $$
DECLARE
    actor int := nullif(current_setting('erp.actor_id',true),'')::int;
    prior exchange_events%ROWTYPE;
    allowed boolean := false;
BEGIN
    IF TG_OP <> 'INSERT' THEN
        RAISE EXCEPTION 'Immutable exchange history' USING ERRCODE='23514';
    END IF;
    NEW.created_at := statement_timestamp();
    IF NEW.actor_id IS DISTINCT FROM actor OR (actor IS NOT NULL AND
       NOT erp_control_has(NEW.company_id,actor,ARRAY['reports.read','journal_entries.read'])) THEN
        RAISE EXCEPTION 'Unauthorised exchange actor' USING ERRCODE='42501';
    END IF;
    IF actor IS NOT NULL AND (NEW.request_key IS NULL OR NEW.request_hash IS NULL OR
       NEW.request_key COLLATE "C" !~ '^[A-Za-z0-9._:-]{8,100}$' OR NEW.request_hash !~ '^[0-9a-f]{64}$') THEN
        RAISE EXCEPTION 'Exchange requires request identity' USING ERRCODE='23514';
    END IF;
    IF TG_TABLE_NAME='exchange_files' THEN
        IF actor IS NULL OR NEW.filename COLLATE "C" !~ '^[a-z0-9_-]+[.](zip|json)$' THEN
            RAISE EXCEPTION 'Invalid file metadata' USING ERRCODE='23514';
        END IF;
        RETURN NEW;
    END IF;
    IF NEW.destination_hash !~ '^[0-9a-f]{64}$' THEN
        RAISE EXCEPTION 'Missing exchange destination' USING ERRCODE='23514';
    END IF;
    IF NEW.action='verified' THEN
        allowed := NEW.channel IS NULL AND NEW.previous_id IS NULL AND actor IS NOT NULL
           AND NEW.key_id IS NOT NULL AND octet_length(NEW.signature)=64
           AND NEW.attempts=0 AND NEW.next_at IS NULL AND NEW.error IS NULL;
    ELSIF NEW.channel IS NOT NULL AND NEW.key_id IS NULL AND NEW.signature IS NULL THEN
        IF NEW.action='pending' THEN
            IF actor IS NULL OR NOT erp_control_has(NEW.company_id,actor,ARRAY['companies.update']) THEN
                RAISE EXCEPTION 'Missing exchange authority' USING ERRCODE='42501';
            END IF;
            allowed := NEW.previous_id IS NULL AND NEW.attempts=0;
        END IF;
        IF NEW.previous_id IS NOT NULL THEN
            SELECT * INTO prior FROM exchange_events
              WHERE id=NEW.previous_id AND company_id=NEW.company_id AND file_id=NEW.file_id
                AND channel=NEW.channel AND destination_hash=NEW.destination_hash;
            IF NOT FOUND OR prior.id>=NEW.id THEN
                RAISE EXCEPTION 'Wrong delivery thread' USING ERRCODE='23514';
            END IF;
            allowed := CASE
                WHEN NEW.action='pending' THEN prior.action='failed' AND NEW.attempts=prior.attempts
                WHEN actor IS NOT NULL THEN false
                WHEN NEW.action='processing' THEN prior.action IN ('pending','failed')
                    AND prior.next_at<=statement_timestamp() AND NEW.attempts=prior.attempts+1
                ELSE prior.action='processing' AND NEW.attempts=prior.attempts AND
                    (NEW.action IN ('unknown','exhausted','sent') OR NEW.action='failed' AND NEW.attempts<4)
            END;
        END IF;
        allowed := allowed AND (NEW.next_at IS NOT NULL)=(NEW.action IN ('pending','processing','failed'))
            AND (NEW.error IS NOT NULL)=(NEW.action IN ('failed','unknown','exhausted'));
    END IF;
    IF allowed IS NOT TRUE THEN
        RAISE EXCEPTION 'Invalid exchange transition' USING ERRCODE='23514';
    END IF;
    RETURN NEW;
END $$;
"""


def upgrade():
    op.execute("""CREATE TABLE exchange_files (
    id INTEGER GENERATED ALWAYS AS IDENTITY,
    company_id INTEGER NOT NULL,
    actor_id INTEGER NOT NULL,
    kind VARCHAR(24) NOT NULL,
    flow VARCHAR(8) NOT NULL,
    target_id INTEGER,
    receipt_ref VARCHAR(64),
    UNIQUE (company_id, receipt_ref),
    CONSTRAINT ck_exchange_receipt CHECK ((kind='receipt')=(receipt_ref IS NOT NULL)),
    filename VARCHAR(120) NOT NULL,
    size INTEGER NOT NULL,
    content BYTEA NOT NULL,
    sha256 VARCHAR(64) NOT NULL,
    request_key VARCHAR(100) NOT NULL,
    request_hash VARCHAR(64) NOT NULL,
    created_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL,
    PRIMARY KEY (id),
    UNIQUE (company_id, id),
    UNIQUE (company_id, request_key),
    CONSTRAINT ck_exchange_flow CHECK (flow IN ('import','export')),
    CONSTRAINT ck_exchange_kind CHECK (kind IN ('bank_statement','payment','counterparty','trade','edi','tax','receipt')),
    CONSTRAINT ck_exchange_content CHECK (size BETWEEN 1 AND 655360 AND size=octet_length(content) AND sha256=encode(sha256(content),'hex'))
)""")
    op.execute("""CREATE UNIQUE INDEX ux_exchange_import ON exchange_files (company_id, kind, sha256) WHERE flow='import'""")
    op.execute("""CREATE TABLE exchange_events (
    id INTEGER GENERATED ALWAYS AS IDENTITY,
    company_id INTEGER NOT NULL,
    file_id INTEGER NOT NULL,
    actor_id INTEGER,
    action VARCHAR(16) NOT NULL,
    previous_id INTEGER,
    channel VARCHAR(10),
    attempts INTEGER NOT NULL,
    next_at TIMESTAMP WITH TIME ZONE,
    error VARCHAR(40),
    destination_hash VARCHAR(64) NOT NULL,
    key_id VARCHAR(60),
    signature BYTEA,
    request_key VARCHAR(100),
    request_hash VARCHAR(64),
    created_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL,
    PRIMARY KEY (id),
    FOREIGN KEY(company_id, file_id) REFERENCES exchange_files (company_id, id),
    UNIQUE (company_id, request_key),
    UNIQUE (previous_id),
    CONSTRAINT ck_exchange_action CHECK (action IN ('verified','pending','processing','sent','failed','unknown','exhausted')),
    CONSTRAINT ck_exchange_attempts CHECK (attempts BETWEEN 0 AND 4),
    CONSTRAINT ck_exchange_channel CHECK (channel IS NULL OR channel IN ('api','webhook','email'))
)""")
    op.execute("""CREATE INDEX ix_exchange_thread ON exchange_events (company_id, file_id, channel, id)""")
    op.execute("""CREATE UNIQUE INDEX ux_exchange_channel ON exchange_events (company_id, file_id, channel) WHERE previous_id IS NULL AND channel IS NOT NULL""")
    db = op.get_bind()
    schema = db.dialect.identifier_preparer.quote_identifier(db.scalar(sa.text("SELECT current_schema()")))
    op.execute(_GUARD.replace("__SCHEMA__", schema))
    op.execute("REVOKE ALL ON FUNCTION erp_exchange_guard() FROM PUBLIC")
    for name in ("exchange_files", "exchange_events"):
        op.execute(f"REVOKE ALL ON {name} FROM PUBLIC, erp_user")
        op.execute(f"REVOKE ALL ON SEQUENCE {name}_id_seq FROM PUBLIC, erp_user")
        op.execute(f"GRANT SELECT, INSERT ON {name} TO erp_user")
        op.execute(f"""CREATE TRIGGER exchange_insert BEFORE INSERT ON {name}
           FOR EACH ROW EXECUTE FUNCTION erp_exchange_guard()""")
        op.execute(f"""CREATE TRIGGER exchange_seal BEFORE UPDATE OR DELETE OR TRUNCATE ON {name}
           FOR EACH STATEMENT EXECUTE FUNCTION erp_exchange_guard()""")
        op.execute(f"""CREATE TRIGGER control_audit_row AFTER INSERT OR UPDATE OR DELETE ON {name}
           FOR EACH ROW EXECUTE FUNCTION erp_control_audit()""")


def downgrade():
    op.execute("LOCK TABLE exchange_files,exchange_events IN ACCESS EXCLUSIVE MODE")
    op.execute("""DO $$ BEGIN
        IF EXISTS (SELECT 1 FROM exchange_files) OR EXISTS (SELECT 1 FROM exchange_events) THEN
            RAISE EXCEPTION 'Cannot remove exchange history';
        END IF;
    END $$""")
    op.drop_table("exchange_events")
    op.drop_table("exchange_files")
    op.execute("DROP FUNCTION erp_exchange_guard()")

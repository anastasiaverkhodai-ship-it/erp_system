"""Company-approved limits, source-bound decisions and final posting gates."""
from alembic import op
import sqlalchemy as sa


revision = "p20ctl261214"
down_revision = "p20audit261214"
branch_labels = None
depends_on = None

# Only the digest of sensitive fields leaves the function. Stable ordering and
# UTC prevent an export, session TZ or physical row rearrangement changing it.
_CARD = """
CREATE FUNCTION erp_control_card(cid int, k text, target int) RETURNS jsonb
LANGUAGE plpgsql STABLE SET search_path = pg_catalog, __SCHEMA__, pg_temp SET timezone='UTC' SET datestyle='ISO, YMD' AS $$
DECLARE
    body jsonb; lines jsonb; refs jsonb; src jsonb; stamp date;
    value numeric; spend boolean := false; title text; code text := 'UAH';
    author int; code_type text; active boolean; period jsonb; rules jsonb;
BEGIN
    IF k='policy' AND cid=target THEN
        SELECT jsonb_build_array(id,name,is_active,chart_of_accounts_template) INTO body
          FROM companies WHERE id=cid AND is_active;
        title := 'Ліміт витрат';
    ELSIF k='period' THEN
        SELECT to_jsonb(p) INTO body FROM accounting_periods p
          WHERE p.company_id=cid AND p.id=target AND status='closed' AND is_locked;
        stamp := (body->>'end_date')::date;
        title := to_char(stamp, 'MM.YYYY');
    ELSIF k='payment' THEN
        SELECT to_jsonb(p), p.amount, p.payment_date, p.currency_code, p.created_by, p.number,
          jsonb_build_array(to_jsonb(b), to_jsonb(d), to_jsonb(c), to_jsonb(t)),
          coalesce(c.name, '—') INTO body,value,stamp,code,author,title,refs,code_type
        FROM payments p
        LEFT JOIN bank_accounts b ON b.company_id=cid AND b.id=p.bank_account_id
        LEFT JOIN cash_desks d ON d.company_id=cid AND d.id=p.cash_desk_id
        LEFT JOIN counterparties c ON c.company_id=cid AND c.id=p.counterparty_id
        LEFT JOIN contracts t ON t.company_id=cid AND t.id=p.contract_id
        WHERE p.company_id=cid AND p.id=target AND p.status='draft' AND p.direction='outgoing';
        spend := true;
    ELSIF k='trade' THEN
        SELECT to_jsonb(t),t.document_date,t.currency_code,t.created_by,t.number,
               t.direction='purchase',jsonb_build_array(to_jsonb(c),to_jsonb(b)), c.name
        INTO body,stamp,code,author,title,spend,refs,code_type FROM trade_documents t
        JOIN counterparties c ON c.company_id=cid AND c.id=t.counterparty_id
        LEFT JOIN contracts b ON b.company_id=cid AND b.id=t.contract_id
        WHERE t.company_id=cid AND t.id=target AND t.status='draft';
        -- Match calculate_invoice_payable_total: round each line before adding exclusive VAT.
        SELECT jsonb_agg(line ORDER BY line_id),
               CASE WHEN bool_and(rate IS NOT NULL) THEN
                   sum(base + CASE WHEN price_mode='exclusive' THEN round(base * rate,2) ELSE 0 END) END
        INTO lines,value FROM (
            SELECT to_jsonb(l) AS line,l.id AS line_id, round(abs(l.quantity*l.unit_price),2) AS base,
                l.tax_price_mode AS price_mode, CASE
                   WHEN l.tax_rate_code IS NULL AND l.tax_price_mode IS NULL AND l.tax_recognition_method IS NULL THEN 0
                   WHEN l.tax_price_mode IS NULL OR l.tax_recognition_method IS NULL THEN NULL
                   WHEN l.tax_rate_code='VAT20' AND stamp>=DATE '2011-01-01' THEN 0.20
                   WHEN l.tax_rate_code='VAT7' AND stamp>=DATE '2014-04-01' THEN 0.07
                   WHEN l.tax_rate_code='VAT14' AND stamp>=DATE '2021-03-01' THEN 0.14
                   WHEN l.tax_rate_code IN ('VAT0','VAT_EXEMPT','VAT_OUT_OF_SCOPE') AND stamp>=DATE '2011-01-01' THEN 0
                END AS rate
            FROM trade_document_lines l WHERE l.company_id=cid AND l.trade_document_id=target
        ) amount_lines;
    ELSIF k='warehouse' THEN
        SELECT to_jsonb(d), d.document_date, d.created_by,d.number,
               d.document_type='receipt',d.document_type
        INTO body,stamp,author,title,spend,code_type FROM documents d
        WHERE d.company_id=cid AND d.id=target AND d.status='draft';
        SELECT jsonb_agg(to_jsonb(l) ORDER BY l.id),sum(abs(l.quantity*l.price))
        INTO lines,value FROM document_lines l WHERE l.document_id=target;
        SELECT jsonb_agg(jsonb_build_array(to_jsonb(r),
             (SELECT jsonb_agg(to_jsonb(l) ORDER BY l.id) FROM accounting_rule_lines l
              WHERE l.accounting_rule_id=r.id)) ORDER BY r.id)
             ,jsonb_agg(jsonb_build_object('id',r.id,'name',r.name) ORDER BY r.id)
        INTO refs,rules FROM accounting_rules r WHERE r.company_id=cid AND r.document_type=code_type
           AND r.is_active AND (body->>'accounting_rule_id' IS NULL OR r.id=(body->>'accounting_rule_id')::int);
    END IF;
    IF body IS NULL THEN RETURN NULL; END IF;
    IF k IN ('payment','warehouse','trade') THEN
        SELECT to_jsonb(p) INTO period FROM accounting_periods p WHERE p.company_id=cid
          AND stamp BETWEEN p.start_date AND p.end_date AND p.status='open' AND NOT p.is_locked;
        active := period IS NOT NULL AND value IS NOT NULL AND (k<>'warehouse' OR rules IS NOT NULL);
    ELSE active := true; END IF;
    src := jsonb_build_array(cid,k,target,body,lines,refs,period);
    RETURN jsonb_build_object('source_hash',encode(sha256(convert_to(src::text,'UTF8')),'hex'),
        'rules',rules,'day',stamp,'author',author,'number',title,'type',code_type,'currency',code,
        'spend',spend,'amount',round(value,2)::text,'ready',active,'rows',jsonb_array_length(lines),
        'direction',body->>'direction','subtype',body->>'kind','rule',body->>'accounting_rule_id',
        'bank',body->>'bank_account_id','cash',body->>'cash_desk_id');
END $$;
"""

_AUTH = """
CREATE FUNCTION erp_control_has(cid integer, who integer, needs text[]) RETURNS boolean
LANGUAGE sql STABLE SET search_path = pg_catalog, __SCHEMA__, pg_temp AS $$
    SELECT count(DISTINCT p.name)=cardinality(needs)
    FROM user_companies m JOIN users u ON u.id=m.user_id AND u.is_active
    JOIN companies c ON c.id=m.company_id AND c.is_active AND c.chart_of_accounts_template='general_291'
    JOIN user_company_roles a ON a.user_id=m.user_id AND a.company_id=m.company_id AND a.is_active
    JOIN role_permissions rp ON rp.role_id=a.role_id JOIN permissions p ON rp.permission_id=p.id
    WHERE m.company_id=cid AND m.user_id=who AND p.name=ANY(needs)
$$;
"""

_RECORD = """
CREATE FUNCTION erp_control_record() RETURNS trigger LANGUAGE plpgsql SECURITY DEFINER
SET search_path = pg_catalog, __SCHEMA__, pg_temp AS $$
DECLARE
    card jsonb; prior control_events%ROWTYPE; policy control_events%ROWTYPE;
    rights text[] := ARRAY['reports.read','journal_entries.read'];
    review text; valid boolean; who integer; condition boolean := false;
BEGIN
    IF TG_OP<>'INSERT' THEN
        RAISE EXCEPTION 'Immutable approval history' USING ERRCODE='23514';
    END IF;
    IF NEW.actor_id::text IS DISTINCT FROM nullif(current_setting('erp.actor_id',true),'') THEN
        RAISE EXCEPTION 'Missing authenticated actor' USING ERRCODE='42501';
    END IF;
    INSERT INTO control_fences(company_id) VALUES(NEW.company_id)
        ON CONFLICT(company_id) DO UPDATE SET company_id=excluded.company_id;
    SELECT * INTO prior FROM control_events WHERE company_id=NEW.company_id AND kind=NEW.kind
      AND target_id=NEW.target_id ORDER BY id DESC LIMIT 1;
    SELECT * INTO policy FROM control_events WHERE company_id=NEW.company_id AND kind='policy'
      AND action='approve' ORDER BY id DESC LIMIT 1;
    card := erp_control_card(NEW.company_id, NEW.kind, NEW.target_id);
    who := (card->>'author')::integer;
    IF card IS NULL OR NOT (card->>'ready')::boolean OR prior.id IS DISTINCT FROM NEW.prev_id
       OR prior.id>=NEW.id OR policy.id IS DISTINCT FROM NEW.policy_id
       OR NEW.source_hash IS DISTINCT FROM card->>'source_hash'
       OR (NEW.kind<>'policy' AND policy.id IS NULL) THEN
        RAISE EXCEPTION 'Stale approval input' USING ERRCODE='23514';
    END IF;
    valid := coalesce(prior.policy_id IS NOT DISTINCT FROM policy.id
                 AND prior.source_hash=NEW.source_hash,false);
    NEW.created_at := statement_timestamp();
    NEW.currency := card->>'currency';
    NEW.amount := (card->>'amount')::numeric;
    IF NEW.kind='policy' THEN
        IF NEW.action<>'propose' THEN NEW.limit_amount:=prior.limit_amount; END IF;
        NEW.amount := NEW.limit_amount;
    ELSE NEW.limit_amount := policy.limit_amount;
    END IF;
    NEW.needs_exception := (card->>'spend')::boolean AND
        (NEW.currency<>'UAH' OR NEW.amount>NEW.limit_amount OR NEW.amount<=0);
    CASE NEW.kind
        WHEN 'policy' THEN review:='journal_entries.approve';
        WHEN 'period' THEN
            rights:=array_append(rights,'accounting.periods.read'); review:='journal_entries.approve';
        WHEN 'warehouse' THEN
            rights:=rights||ARRAY['documents.read','accounting_rules.read']; review:='documents.approve';
        WHEN 'trade' THEN
            rights:=rights||ARRAY['trade_documents.read','counterparties.read']; review:='trade_documents.confirm';
        WHEN 'payment' THEN
            rights:=rights||ARRAY['payments.read','counterparties.read','cash_desks.read','bank_accounts.read'];
            review:='journal_entries.approve';
        ELSE RAISE EXCEPTION 'Unknown approval kind' USING ERRCODE='23514';
    END CASE;
    IF NEW.action IN ('submit','propose') THEN
        condition := (NEW.kind='policy')=(NEW.action='propose')
           AND (who IS NULL OR who=NEW.actor_id)
           AND (NOT valid OR prior.action IN ('reject','withdraw') OR NEW.kind='policy' AND prior.action='approve');
        NEW.submitter_id := NEW.actor_id;
        NEW.reviewer_id := NULL;
        rights:=array_append(rights,CASE NEW.kind WHEN 'policy' THEN 'companies.update'
            WHEN 'period' THEN 'accounting.periods.manage' WHEN 'warehouse' THEN 'documents.create'
            WHEN 'trade' THEN 'trade_documents.create' ELSE 'payments.manage' END);
    ELSE
        NEW.submitter_id := prior.submitter_id;
        NEW.reviewer_id := prior.reviewer_id;
        IF NEW.action='withdraw' THEN
            condition := valid AND prior.submitter_id=NEW.actor_id AND
              (prior.action IN ('submit','propose') OR (prior.action IN ('approve','allow') AND NEW.kind<>'policy'));
        ELSIF NEW.action IN ('allow','reject') AND prior.action='approve' THEN
            condition := valid AND prior.needs_exception AND NEW.actor_id NOT IN (prior.submitter_id,prior.reviewer_id);
            rights:=array_append(rights,'companies.update');
        ELSIF NEW.action IN ('approve','reject') THEN
            condition := valid AND prior.action IN ('submit','propose') AND NEW.actor_id<>prior.submitter_id;
            rights:=array_append(rights,review);
            NEW.reviewer_id:=NEW.actor_id;
        END IF;
    END IF;
    IF NEW.kind='warehouse' THEN
        IF NEW.action<>'submit' THEN NEW.rule_id:=prior.rule_id; END IF;
        IF NEW.rule_id IS NULL AND jsonb_array_length(card->'rules')=1 THEN
            NEW.rule_id:=(card#>>'{rules,0,id}')::int;
        END IF;
        IF NOT EXISTS (SELECT 1 FROM jsonb_array_elements(card->'rules') r WHERE (r->>'id')::int=NEW.rule_id) THEN
            RAISE EXCEPTION 'Choose a rule for this receipt' USING ERRCODE='23514';
        END IF;
    ELSE NEW.rule_id:=NULL;
    END IF;
    IF NOT erp_control_has(NEW.company_id,NEW.actor_id,rights) THEN
        RAISE EXCEPTION 'Missing approval permission' USING ERRCODE='42501';
    END IF;
    IF condition IS NOT TRUE THEN
        RAISE EXCEPTION 'Invalid approval transition' USING ERRCODE='23514';
    END IF;
    RETURN NEW;
END $$;
"""
_APPLY = """
CREATE FUNCTION erp_control_apply() RETURNS trigger LANGUAGE plpgsql SECURITY DEFINER
SET search_path = pg_catalog, __SCHEMA__, pg_temp AS $$
DECLARE
    before_row jsonb; after_row jsonb; cid int; target int; k text; pol int;
    prev_status text; next_status text; stamp date; old_day date;
    card jsonb; decision control_events%ROWTYPE; parent_state text;
    actor int := nullif(current_setting('erp.actor_id',true),'')::int;
BEGIN
    IF TG_OP<>'INSERT' THEN before_row:=to_jsonb(OLD); END IF;
    IF TG_OP<>'DELETE' THEN after_row:=to_jsonb(NEW); END IF;
    cid:=coalesce(after_row->>'company_id',before_row->>'company_id')::int;
    target:=coalesce(after_row->>'id',before_row->>'id')::int;
    IF TG_TABLE_NAME='document_lines' THEN
        SELECT company_id, status, document_date INTO cid,parent_state,old_day FROM documents
          WHERE id=coalesce(after_row->>'document_id',before_row->>'document_id')::int;
    ELSIF TG_TABLE_NAME='trade_document_lines' THEN
        SELECT status, document_date INTO parent_state,old_day FROM trade_documents WHERE company_id=cid AND
          id=coalesce(after_row->>'trade_document_id',before_row->>'trade_document_id')::int;
    ELSIF TG_TABLE_NAME='accounting_rule_lines' THEN
        SELECT company_id INTO cid FROM accounting_rules
          WHERE id=coalesce(after_row->>'accounting_rule_id',before_row->>'accounting_rule_id')::int;
    END IF;
    IF cid IS NULL THEN RETURN coalesce(NEW,OLD); END IF;
    IF TG_OP='UPDATE' AND before_row->>'company_id' IS DISTINCT FROM after_row->>'company_id' THEN
        RAISE EXCEPTION 'Cannot change control company' USING ERRCODE='23514';
    END IF;
    IF TG_TABLE_NAME='payments' AND TG_OP='UPDATE' AND before_row->>'status'='cancelled'
       AND (before_row->>'cancelled_at' IS DISTINCT FROM after_row->>'cancelled_at'
            OR before_row->>'cancellation_entry_date' IS DISTINCT FROM after_row->>'cancellation_entry_date') THEN
        RAISE EXCEPTION 'Immutable cancellation date' USING ERRCODE='23514';
    END IF;
    -- Serialize changes to the approval basis and the activation of a first policy.
    INSERT INTO control_fences(company_id) VALUES(cid)
        ON CONFLICT(company_id) DO UPDATE SET company_id=excluded.company_id;
    SELECT max(id) INTO pol FROM control_events WHERE company_id=cid AND kind='policy' AND action='approve';
    IF pol IS NULL THEN RETURN coalesce(NEW,OLD); END IF;

    IF TG_TABLE_NAME IN ('document_lines','trade_document_lines') THEN
        IF parent_state='draft' AND EXISTS (SELECT 1 FROM accounting_periods p WHERE p.company_id=cid
             AND old_day BETWEEN p.start_date AND p.end_date AND (p.status<>'open' OR p.is_locked)) THEN
            RAISE EXCEPTION 'Closed draft period' USING ERRCODE='23514';
        END IF;
        IF (TG_OP='UPDATE' AND (before_row->>'document_id' IS DISTINCT FROM after_row->>'document_id'
             OR before_row->>'trade_document_id' IS DISTINCT FROM after_row->>'trade_document_id'))
           OR (parent_state IS NOT NULL AND parent_state<>'draft' AND TG_OP<>'INSERT') THEN
            RAISE EXCEPTION 'Protected document details' USING ERRCODE='23514';
        END IF;
        IF parent_state IS NOT NULL AND parent_state<>'draft' AND TG_OP='INSERT' AND NOT (
            TG_TABLE_NAME='document_lines' AND EXISTS (SELECT 1 FROM documents d WHERE d.id=(after_row->>'document_id')::int
             AND d.company_id=cid AND d.xmin::text=pg_current_xact_id()::xid::text)) THEN
            RAISE EXCEPTION 'Protected document lines' USING ERRCODE='23514';
        END IF;
        RETURN coalesce(NEW,OLD);
    END IF;
    IF TG_TABLE_NAME NOT IN ('payments','documents','trade_documents','accounting_periods') THEN
        RETURN coalesce(NEW,OLD);
    END IF;
    prev_status:=before_row->>'status'; next_status:=after_row->>'status';
    IF TG_TABLE_NAME='accounting_periods' THEN
        IF TG_OP='INSERT' OR (prev_status='open' AND NOT (before_row->>'is_locked')::boolean) THEN
            RETURN coalesce(NEW,OLD);
        END IF;
        IF TG_OP<>'UPDATE' OR next_status<>'open' OR (after_row->>'is_locked')::boolean
          OR before_row-ARRAY['status','is_locked','closed_at']<>after_row-ARRAY['status','is_locked','closed_at'] THEN
            RAISE EXCEPTION 'Protected accounting period' USING ERRCODE='23514';
        END IF;
        k:='period';
    ELSE
        k:=CASE TG_TABLE_NAME WHEN 'payments' THEN 'payment' WHEN 'documents' THEN 'warehouse' ELSE 'trade' END;
        stamp:=coalesce(after_row->>'payment_date',after_row->>'document_date')::date;
        old_day:=coalesce(before_row->>'payment_date',before_row->>'document_date')::date;
        IF TG_OP='UPDATE' AND (before_row->>'id'<>after_row->>'id' OR
             before_row->>'created_by'<>after_row->>'created_by' OR
             (k='payment' AND before_row->>'direction'<>after_row->>'direction')) THEN
            RAISE EXCEPTION 'Protected source identity' USING ERRCODE='23514';
        END IF;
        IF prev_status='draft' AND EXISTS (SELECT 1 FROM accounting_periods p WHERE p.company_id=cid
             AND old_day BETWEEN p.start_date AND p.end_date AND (p.status<>'open' OR p.is_locked)) THEN
            RAISE EXCEPTION 'Closed source period' USING ERRCODE='23514';
        END IF;
        IF TG_OP='INSERT' AND next_status<>'draft' AND k<>'warehouse' THEN
            RAISE EXCEPTION 'Use a draft' USING ERRCODE='23514';
        END IF;
        IF k IN ('payment','trade','warehouse') AND prev_status<>'draft' THEN
            IF prev_status IN ('cancelled','reversed') AND next_status IS DISTINCT FROM prev_status THEN
                RAISE EXCEPTION 'Terminal state is immutable' USING ERRCODE='23514';
            END IF;
            IF TG_OP='DELETE' OR before_row-ARRAY['status','updated_at','cancelled_at','cancellation_entry_date','cancelled_by',
                'reversed_at','reversed_by','accounting_rule_id']
               <>after_row-ARRAY['status','updated_at','cancelled_at','cancellation_entry_date','cancelled_by',
                'reversed_at','reversed_by','accounting_rule_id'] THEN
                RAISE EXCEPTION 'Protected approved amounts and references' USING ERRCODE='23514';
            END IF;
            IF k='warehouse' AND before_row->>'accounting_rule_id' IS DISTINCT FROM after_row->>'accounting_rule_id' THEN
                SELECT * INTO decision FROM control_events e WHERE e.company_id=cid AND e.kind=k
                    AND e.target_id=target ORDER BY e.id DESC LIMIT 1;
                IF before_row->>'accounting_rule_id' IS NOT NULL OR decision.rule_id IS NULL
                     OR decision.rule_id IS DISTINCT FROM (after_row->>'accounting_rule_id')::int THEN
                    RAISE EXCEPTION 'Unexpected warehouse posting rule' USING ERRCODE='23514';
                END IF;
            END IF;
        END IF;
        IF TG_OP='UPDATE' AND prev_status<>'draft' AND next_status='draft' THEN
            RAISE EXCEPTION 'Cannot restore a finalized draft' USING ERRCODE='23514';
        END IF;
        IF next_status='draft' AND EXISTS (SELECT 1 FROM accounting_periods p WHERE p.company_id=cid
            AND stamp BETWEEN p.start_date AND p.end_date AND (p.status<>'open' OR p.is_locked)) THEN
            RAISE EXCEPTION 'Closed destination period' USING ERRCODE='23514';
        END IF;
        IF TG_OP<>'UPDATE' OR prev_status<>'draft' OR next_status IN ('draft','cancelled') THEN
            RETURN coalesce(NEW,OLD);
        END IF;
        IF next_status<>(CASE WHEN k='warehouse' THEN 'posted' ELSE 'confirmed' END)
           OR before_row-ARRAY['status','posted_at','confirmed_at','updated_at','cash_account_id_snapshot']
              <>after_row-ARRAY['status','posted_at','confirmed_at','updated_at','cash_account_id_snapshot'] THEN
            RAISE EXCEPTION 'Recheck material changes before posting' USING ERRCODE='23514';
        END IF;
        IF k='payment' AND after_row->>'direction'='incoming' THEN RETURN NEW; END IF;
        -- A shipment generated in the same transaction inherits its confirmed trade
        -- document. Internal transfers are separately bound to their valuation layers.
        IF k='warehouse' AND (
            EXISTS (SELECT 1 FROM trade_fulfillments f JOIN trade_documents t
               ON t.id=f.trade_document_id AND t.company_id=f.company_id
               WHERE f.company_id=cid AND f.warehouse_document_id=target AND t.status IN ('confirmed','partially_fulfilled','fulfilled'))
            OR EXISTS (SELECT 1 FROM warehouse_transfer_lines l WHERE l.company_id=cid
                AND target IN (l.issue_document_id,l.receipt_document_id))
            OR EXISTS (SELECT 1 FROM trade_return_events r WHERE r.company_id=cid AND r.return_document_id=target)
        ) THEN RETURN NEW; END IF;
    END IF;
    SELECT * INTO decision FROM control_events e WHERE e.company_id=cid AND e.kind=k
        AND e.target_id=target ORDER BY e.id DESC LIMIT 1;
    card:=erp_control_card(cid,k,target);
    IF actor IS NULL OR decision.id IS NULL OR decision.policy_id IS DISTINCT FROM pol
       OR card IS NULL OR (card->>'ready')::boolean IS NOT TRUE
       OR decision.source_hash IS DISTINCT FROM card->>'source_hash'
       OR decision.action<>(CASE WHEN decision.needs_exception THEN 'allow' ELSE 'approve' END)
       OR NOT erp_control_has(cid, actor, ARRAY[CASE k WHEN 'period' THEN 'accounting.periods.manage'
            WHEN 'trade' THEN 'trade_documents.confirm' WHEN 'warehouse' THEN 'documents.approve'
            ELSE 'payments.manage' END]) THEN
        RAISE EXCEPTION 'Independent control required' USING ERRCODE='23514';
    END IF;
    RETURN NEW;
END $$;
"""

_INITIAL = """
CREATE FUNCTION erp_control_initial() RETURNS trigger LANGUAGE plpgsql SECURITY DEFINER
SET search_path = pg_catalog, __SCHEMA__, pg_temp AS $$
BEGIN
    IF NEW.status='posted' AND EXISTS (SELECT 1 FROM control_events WHERE company_id=NEW.company_id
           AND kind='policy' AND action='approve') AND NOT EXISTS (
           SELECT 1 FROM opening_balance_details WHERE company_id=NEW.company_id AND stock_document_id=NEW.id)
        AND NOT EXISTS (SELECT 1 FROM trade_return_events WHERE company_id=NEW.company_id AND return_document_id=NEW.id)
        AND NOT EXISTS (SELECT 1 FROM warehouse_transfer_lines WHERE company_id=NEW.company_id
                        AND NEW.id IN (issue_document_id,receipt_document_id)) THEN
        RAISE EXCEPTION 'Unbound initial warehouse posting' USING ERRCODE='23514';
    END IF;
    RETURN NULL;
END $$;
"""

_TREASURY = """
CREATE FUNCTION erp_control_treasury() RETURNS trigger LANGUAGE plpgsql SECURITY DEFINER
SET search_path = pg_catalog, __SCHEMA__, pg_temp AS $$
DECLARE
    pol integer; prior control_events%ROWTYPE; card jsonb; same boolean;
BEGIN
    SELECT max(id) INTO pol FROM control_events WHERE company_id=NEW.company_id
        AND kind='policy' AND action='approve';
    IF pol IS NULL THEN RETURN NULL; END IF;
    card:=erp_control_card(NEW.company_id,'payment',NEW.payment_id);
    IF card IS NULL THEN RETURN NULL; END IF;
    SELECT * INTO prior FROM control_events WHERE company_id=NEW.company_id AND kind='payment'
        AND target_id=NEW.payment_id ORDER BY id DESC LIMIT 1;
    same:=coalesce(prior.policy_id=pol AND prior.source_hash=card->>'source_hash',false);
    -- A pre-existing treasury decision cannot approve a different revision.
    -- Rejections/withdrawals cancel the payment in the treasury lifecycle.
    IF NEW.action='submit' AND same AND prior.action IN ('submit','approve','allow') THEN RETURN NULL; END IF;
    IF NEW.action='approve' AND same AND prior.action IN ('approve','allow') THEN RETURN NULL; END IF;
    IF NEW.action='approve' AND (NOT same OR prior.action<>'submit') THEN
        RAISE EXCEPTION 'Resubmit the current revision for review' USING ERRCODE='23514';
    END IF;
    IF NEW.action IN ('reject','withdraw') AND
       (NOT same OR prior.action<>'submit' OR (card->>'ready')::boolean IS NOT TRUE) THEN
        RETURN NULL;
    END IF;
    INSERT INTO control_events(company_id, kind, target_id, action, actor_id, prev_id, policy_id,
        source_hash, reason, request_key, request_hash)
    VALUES(NEW.company_id,'payment',NEW.payment_id,NEW.action,NEW.actor_id,prior.id,pol,
        card->>'source_hash',coalesce(NEW.reason,'Рішення казначейства №'||NEW.id),
        'treasury:'||NEW.id,NEW.request_hash);
    RETURN NULL;
END $$;
"""

_SOURCES = ("payments", "documents", "trade_documents", "document_lines", "trade_document_lines",
            "accounting_periods", "bank_accounts", "cash_desks", "counterparties", "contracts",
            "accounting_rules", "accounting_rule_lines")


def upgrade():
    db = op.get_bind()
    schema = db.dialect.identifier_preparer.quote_identifier(db.scalar(sa.text("SELECT current_schema()")))
    op.add_column("payments", sa.Column("cancellation_entry_date", sa.Date(), nullable=True))
    op.create_check_constraint("ck_payment_cancellation_day", "payments",
        "cancellation_entry_date IS NULL OR (status = 'cancelled' AND confirmed_at IS NOT NULL AND cancelled_at IS NOT NULL AND cancellation_entry_date >= payment_date AND cancellation_entry_date = (cancelled_at AT TIME ZONE 'Europe/Kyiv')::date)")
    op.execute("CREATE TABLE control_fences(company_id INTEGER PRIMARY KEY)")
    op.execute("""
        CREATE TABLE control_events (
            id INTEGER GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
            company_id INTEGER NOT NULL, kind VARCHAR(12) NOT NULL, target_id INTEGER NOT NULL,
            action VARCHAR(12) NOT NULL, actor_id INTEGER NOT NULL, prev_id INTEGER, policy_id INTEGER,
            submitter_id INTEGER NOT NULL, reviewer_id INTEGER, rule_id INTEGER, amount NUMERIC(38,2),
            currency VARCHAR(3) NOT NULL, limit_amount NUMERIC(16,2) NOT NULL, needs_exception BOOLEAN NOT NULL,
            source_hash VARCHAR(64) NOT NULL, reason VARCHAR(240) NOT NULL, request_key VARCHAR(100) NOT NULL,
            request_hash VARCHAR(64) NOT NULL, created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
            UNIQUE(company_id,request_key),
            CONSTRAINT ck_control_kind CHECK (kind IN ('policy','trade','warehouse','payment','period')),
            CONSTRAINT ck_control_action CHECK (action IN ('propose','submit','approve','allow','reject','withdraw')),
            CONSTRAINT ck_control_reason CHECK (char_length(btrim(reason)) BETWEEN 3 AND 240),
            CONSTRAINT ck_control_hash CHECK (request_hash ~ '^[0-9a-f]{64}$' AND source_hash ~ '^[0-9a-f]{64}$'),
            CONSTRAINT ck_control_key CHECK (request_key COLLATE "C" ~ '^[a-zA-Z0-9._:-]{8,100}$'),
            CONSTRAINT ck_control_limit CHECK (limit_amount > 0 AND limit_amount <= 99999999999999.99)
        )
    """)
    op.create_index("ix_control_target", "control_events", ["company_id", "kind", "target_id", "id"])
    for fn in (_CARD, _AUTH, _RECORD, _APPLY, _INITIAL, _TREASURY):
        op.execute(fn.replace("__SCHEMA__", schema))
    op.execute("REVOKE ALL ON FUNCTION erp_control_card(integer,text,integer),erp_control_has(integer,integer,text[]),"
               "erp_control_record(),erp_control_apply(),erp_control_initial() FROM PUBLIC")
    op.execute("GRANT EXECUTE ON FUNCTION erp_control_card(integer,text,integer) TO erp_user")
    op.execute("CREATE TRIGGER control_insert BEFORE INSERT ON control_events FOR EACH ROW EXECUTE FUNCTION erp_control_record()")
    op.execute("CREATE TRIGGER control_protect BEFORE UPDATE OR DELETE OR TRUNCATE ON control_events "
               "FOR EACH STATEMENT EXECUTE FUNCTION erp_control_record()")
    op.execute("CREATE TRIGGER control_audit_row AFTER INSERT OR UPDATE OR DELETE ON control_events "
               "FOR EACH ROW EXECUTE FUNCTION erp_control_audit()")
    for table in _SOURCES:
        op.execute(f"CREATE TRIGGER control_guard BEFORE INSERT OR UPDATE OR DELETE ON {table} "
                   "FOR EACH ROW EXECUTE FUNCTION erp_control_apply()")
    op.execute("CREATE CONSTRAINT TRIGGER control_initial AFTER INSERT ON documents DEFERRABLE INITIALLY DEFERRED "
               "FOR EACH ROW WHEN (NEW.status='posted') EXECUTE FUNCTION erp_control_initial()")
    op.execute("REVOKE ALL ON FUNCTION erp_control_treasury() FROM PUBLIC")
    op.execute("""CREATE TRIGGER control_treasury AFTER INSERT ON treasury_events FOR EACH ROW
        WHEN (NEW.action IN ('submit','approve','reject','withdraw')) EXECUTE FUNCTION erp_control_treasury()""")
    op.execute("REVOKE ALL ON control_events,control_fences FROM PUBLIC,erp_user")
    op.execute("REVOKE ALL ON SEQUENCE control_events_id_seq FROM PUBLIC,erp_user")
    op.execute("GRANT SELECT, INSERT ON control_events TO erp_user")


def downgrade():
    op.execute("LOCK TABLE control_events IN ACCESS EXCLUSIVE MODE")
    op.execute("""DO $$ BEGIN
        IF EXISTS (SELECT 1 FROM control_events) THEN
            RAISE EXCEPTION 'Cannot remove approval history';
        END IF;
    END $$""")
    op.execute("""DO $$ BEGIN
        IF EXISTS (SELECT 1 FROM payments WHERE cancellation_entry_date IS NOT NULL) THEN
            RAISE EXCEPTION 'Cannot remove payment cancellation dates';
        END IF;
    END $$""")
    op.execute("DROP TRIGGER control_treasury ON treasury_events")
    op.execute("DROP FUNCTION erp_control_treasury()")
    op.execute("DROP TRIGGER control_initial ON documents")
    for table in _SOURCES:
        op.execute(f"DROP TRIGGER control_guard ON {table}")
    op.execute("DROP TABLE control_events")
    for fn in ("erp_control_initial()", "erp_control_apply()", "erp_control_record()",
               "erp_control_has(integer,integer,text[])", "erp_control_card(integer,text,integer)"):
        op.execute(f"DROP FUNCTION {fn}")
    op.execute("DROP TABLE control_fences")
    op.drop_constraint("ck_payment_cancellation_day", "payments", type_="check")
    op.drop_column("payments", "cancellation_entry_date")

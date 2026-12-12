"""Independent documentary personnel reporting facts; no statutory mapping approval.

Append-only native bytes/paper evidence and factual reviews. Existing payroll,
financial amounts, report artifacts and normative registries remain unchanged.
"""
from alembic import op
revision = 'p13persfact261208'
down_revision = 'p13empmonth261208'
branch_labels = None
depends_on = None

_TABLES = ('payroll_personnel_reporting_facts', 'payroll_personnel_reporting_fact_reviews')

_TABLE_DDL = (
    r"""CREATE TABLE payroll_personnel_reporting_facts (
	id SERIAL NOT NULL,
	company_id INTEGER NOT NULL,
	employee_id INTEGER NOT NULL,
	employment_contract_id INTEGER,
	employment_event_id INTEGER,
	fact_kind VARCHAR(32) NOT NULL,
	valid_from DATE NOT NULL,
	valid_to DATE NOT NULL,
	supersedes_id INTEGER,
	revision INTEGER NOT NULL,
	request_key VARCHAR(120) NOT NULL,
	payload JSONB NOT NULL,
	fingerprint VARCHAR(64) NOT NULL,
	source_snapshot JSONB NOT NULL,
	source_sha256 VARCHAR(64) NOT NULL,
	document_content BYTEA,
	document_sha256 VARCHAR(64),
	document_size INTEGER NOT NULL,
	created_by INTEGER NOT NULL,
	created_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL,
	PRIMARY KEY (id),
	CONSTRAINT uq_personnel_fact_company UNIQUE (company_id, id),
	CONSTRAINT uq_personnel_fact_request UNIQUE (company_id, request_key),
	CONSTRAINT fk_personnel_fact_employee FOREIGN KEY(company_id, employee_id) REFERENCES employees (company_id, id) ON DELETE RESTRICT,
	CONSTRAINT fk_personnel_fact_contract FOREIGN KEY(company_id, employment_contract_id) REFERENCES employment_contracts (company_id, id) ON DELETE RESTRICT,
	CONSTRAINT fk_personnel_fact_event FOREIGN KEY(company_id, employment_event_id) REFERENCES employment_events (company_id, id) ON DELETE RESTRICT,
	CONSTRAINT fk_personnel_fact_parent FOREIGN KEY(company_id, supersedes_id) REFERENCES payroll_personnel_reporting_facts (company_id, id) ON DELETE RESTRICT,
	CONSTRAINT fk_personnel_fact_creator FOREIGN KEY(created_by) REFERENCES users (id) ON DELETE RESTRICT,
	CONSTRAINT ck_personnel_fact_kind CHECK (fact_kind IN ('citizenship','gender','nonfixed_work_time','new_workplace')),
	CONSTRAINT ck_personnel_fact_dates CHECK (valid_to>=valid_from),
	CONSTRAINT ck_personnel_fact_revision CHECK ((supersedes_id IS NULL AND revision=1) OR (supersedes_id IS NOT NULL AND revision>1)),
	CONSTRAINT ck_personnel_fact_payload CHECK (jsonb_typeof(payload)='object' AND jsonb_typeof(source_snapshot)='object'),
	CONSTRAINT ck_personnel_fact_hash CHECK (fingerprint ~ '^[0-9a-f]{64}$' AND source_sha256 ~ '^[0-9a-f]{64}$'),
	CONSTRAINT ck_personnel_fact_document CHECK ((document_content IS NULL AND document_sha256 IS NULL AND document_size=0) OR (document_content IS NOT NULL AND document_sha256 ~ '^[0-9a-f]{64}$' AND document_size=octet_length(document_content) AND document_size BETWEEN 1 AND 2097152))
)""",
    r"""CREATE TABLE payroll_personnel_reporting_fact_reviews (
	id SERIAL NOT NULL,
	company_id INTEGER NOT NULL,
	fact_id INTEGER NOT NULL,
	decision VARCHAR(12) NOT NULL,
	reviewed_by INTEGER NOT NULL,
	review_reference VARCHAR(1000) NOT NULL,
	reviewed_fingerprint VARCHAR(64) NOT NULL,
	reviewed_source_sha256 VARCHAR(64) NOT NULL,
	reviewed_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL,
	PRIMARY KEY (id),
	CONSTRAINT uq_personnel_fact_review_company UNIQUE (company_id, id),
	CONSTRAINT uq_personnel_fact_review_request UNIQUE (company_id, fact_id),
	CONSTRAINT fk_personnel_fact_review_request FOREIGN KEY(company_id, fact_id) REFERENCES payroll_personnel_reporting_facts (company_id, id) ON DELETE RESTRICT,
	CONSTRAINT fk_personnel_fact_reviewer FOREIGN KEY(reviewed_by) REFERENCES users (id) ON DELETE RESTRICT,
	CONSTRAINT ck_personnel_fact_review_decision CHECK (decision IN ('approved','rejected') AND length(trim(review_reference))>=10),
	CONSTRAINT ck_personnel_fact_review_hash CHECK (reviewed_fingerprint ~ '^[0-9a-f]{64}$' AND reviewed_source_sha256 ~ '^[0-9a-f]{64}$')
)""",
)

_INDEX_DDL = (
    r"""CREATE INDEX ix_personnel_fact_scope ON payroll_personnel_reporting_facts (company_id, employee_id, fact_kind, valid_from, valid_to)""",
)

_FUNCTIONS = (
    r"""CREATE FUNCTION erp_persfact_text(j jsonb, min_len integer, max_len integer, optional_value boolean DEFAULT false)
RETURNS boolean LANGUAGE sql IMMUTABLE AS $$
  SELECT CASE WHEN j='null'::jsonb THEN optional_value ELSE coalesce(jsonb_typeof(j)='string'
    AND length(j#>>'{}') BETWEEN min_len AND max_len AND (j#>>'{}')=btrim(j#>>'{}'),false) END$$;""",
    r"""CREATE FUNCTION erp_persfact_immutable() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
  RAISE EXCEPTION 'Personnel reporting documentary facts and reviews are append-only' USING ERRCODE='23514';
END$$;""",
    r"""CREATE FUNCTION erp_persfact_payload_check(f payroll_personnel_reporting_facts) RETURNS void LANGUAGE plpgsql AS $$
DECLARE p jsonb:=f.payload; d jsonb:=p->'document'; issued date; received date; workplace date;
  expected jsonb; text_body text; name text;
BEGIN
  IF erp_psp_keys(p,ARRAY['schema','company_id','employee_id','request_key','fact_kind','value','workplace_created_on',
      'employment_contract_id','employment_event_id','valid_from','valid_to','supersedes_id','correction_reason','document']) IS DISTINCT FROM true
    OR erp_psp_keys(d,ARRAY['document_kind','document_reference','document_number','issued_on','received_on','source_kind',
      'archive_reference','content_media_type','content_sha256','content_size']) IS DISTINCT FROM true THEN
    RAISE EXCEPTION 'Personnel fact requires the complete typed payload and document metadata' USING ERRCODE='23514'; END IF;
  IF f.fact_kind NOT IN ('citizenship','gender','nonfixed_work_time','new_workplace')
    OR f.valid_from IS NULL OR f.valid_to IS NULL OR f.valid_to<f.valid_from
    OR erp_persfact_text(p->'request_key',8,120) IS DISTINCT FROM true
    OR erp_persfact_text(p->'correction_reason',10,1000,true) IS DISTINCT FROM true
    OR erp_persfact_text(d->'document_reference',8,1000) IS DISTINCT FROM true
    OR erp_persfact_text(d->'document_number',1,150,true) IS DISTINCT FROM true
    OR erp_persfact_text(d->'archive_reference',8,1000,true) IS DISTINCT FROM true
    OR jsonb_typeof(d->'document_kind') IS DISTINCT FROM 'string'
    OR d->>'document_kind' NOT IN ('identity_document','citizenship_record','employment_order','workplace_record') THEN
    RAISE EXCEPTION 'Personnel fact scope, dates or documentary references invalid' USING ERRCODE='23514'; END IF;
  FOREACH name IN ARRAY ARRAY['company_id','employee_id','employment_contract_id','employment_event_id','supersedes_id'] LOOP
    IF p->name<>'null'::jsonb AND (jsonb_typeof(p->name)<>'number' OR p->>name !~ '^[1-9][0-9]*$') THEN
      RAISE EXCEPTION 'Personnel fact identifiers must be positive native integers' USING ERRCODE='23514'; END IF;
  END LOOP;
  IF jsonb_typeof(d->'issued_on') IS DISTINCT FROM 'string' OR jsonb_typeof(d->'received_on') IS DISTINCT FROM 'string'
    OR d->>'issued_on' !~ '^[0-9]{4}-[0-9]{2}-[0-9]{2}$' OR d->>'received_on' !~ '^[0-9]{4}-[0-9]{2}-[0-9]{2}$'
    OR (p->'workplace_created_on'<>'null'::jsonb AND (jsonb_typeof(p->'workplace_created_on')<>'string'
      OR p->>'workplace_created_on' !~ '^[0-9]{4}-[0-9]{2}-[0-9]{2}$')) THEN
    RAISE EXCEPTION 'Personnel documentary dates must be explicit canonical dates' USING ERRCODE='23514'; END IF;
  issued:=(d->>'issued_on')::date; received:=(d->>'received_on')::date; workplace:=(p->>'workplace_created_on')::date;
  IF issued>received OR (f.fact_kind='gender' AND p->'value' NOT IN ('"Ж"'::jsonb,'"Ч"'::jsonb))
    OR (f.fact_kind<>'gender' AND jsonb_typeof(p->'value') IS DISTINCT FROM 'boolean')
    OR (f.fact_kind IN ('citizenship','gender') AND (f.employment_contract_id IS NOT NULL OR f.employment_event_id IS NOT NULL
      OR d->>'document_kind' NOT IN ('identity_document','citizenship_record')))
    OR (f.fact_kind IN ('nonfixed_work_time','new_workplace') AND (f.employment_contract_id IS NULL
      OR d->>'document_kind' NOT IN ('employment_order','workplace_record')))
    OR (f.fact_kind='new_workplace' AND (f.employment_event_id IS NULL OR ((p->>'value')::boolean IS DISTINCT FROM (workplace IS NOT NULL))
      OR workplace>f.valid_from))
    OR (f.fact_kind<>'new_workplace' AND workplace IS NOT NULL)
    OR ((f.supersedes_id IS NULL) IS DISTINCT FROM (p->'correction_reason'='null'::jsonb)) THEN
    RAISE EXCEPTION 'Personnel fact value, documentary category or correction is inconsistent' USING ERRCODE='23514'; END IF;
  IF d->>'source_kind'='uploaded_copy' THEN
    IF f.document_content IS NULL OR octet_length(f.document_content) NOT BETWEEN 1 AND 2097152
      OR f.document_size IS DISTINCT FROM octet_length(f.document_content)
      OR f.document_sha256 IS DISTINCT FROM encode(sha256(f.document_content),'hex')
      OR d->'archive_reference' IS DISTINCT FROM 'null'::jsonb
      OR d->>'content_media_type' IS NULL OR d->>'content_media_type' NOT IN ('application/pdf','image/png','image/jpeg','text/plain') THEN
      RAISE EXCEPTION 'Personnel uploaded document requires actual bytes, size, format and SHA256' USING ERRCODE='23514'; END IF;
    IF (d->>'content_media_type'='application/pdf' AND substring(f.document_content from 1 for 5)<>decode('255044462d','hex'))
      OR (d->>'content_media_type'='image/png' AND substring(f.document_content from 1 for 8)<>decode('89504e470d0a1a0a','hex'))
      OR (d->>'content_media_type'='image/jpeg' AND substring(f.document_content from 1 for 3)<>decode('ffd8ff','hex')) THEN
      RAISE EXCEPTION 'Personnel document bytes do not match the declared format' USING ERRCODE='23514'; END IF;
    IF d->>'content_media_type'='text/plain' THEN text_body:=convert_from(f.document_content,'UTF8'); END IF;
  ELSIF d->>'source_kind'='paper_archive' THEN
    IF f.document_content IS NOT NULL OR f.document_sha256 IS NOT NULL OR f.document_size<>0
      OR d->'content_media_type' IS DISTINCT FROM 'null'::jsonb OR d->'archive_reference'='null'::jsonb THEN
      RAISE EXCEPTION 'Paper personnel evidence needs its actual archive reference without fabricated digital bytes/hash' USING ERRCODE='23514'; END IF;
  ELSE RAISE EXCEPTION 'Unsupported personnel documentary source kind' USING ERRCODE='23514'; END IF;
  expected:=jsonb_build_object('schema','payroll-personnel-reporting-fact-v1','company_id',f.company_id,'employee_id',f.employee_id,
    'request_key',f.request_key,'fact_kind',f.fact_kind,'value',p->'value','workplace_created_on',workplace,
    'employment_contract_id',f.employment_contract_id,'employment_event_id',f.employment_event_id,'valid_from',f.valid_from,'valid_to',f.valid_to,
    'supersedes_id',f.supersedes_id,'correction_reason',p->'correction_reason',
    'document',jsonb_build_object('document_kind',d->'document_kind','document_reference',d->'document_reference','document_number',d->'document_number',
      'issued_on',issued,'received_on',received,'source_kind',d->'source_kind','archive_reference',d->'archive_reference',
      'content_media_type',d->'content_media_type','content_sha256',f.document_sha256,'content_size',f.document_size));
  IF p IS DISTINCT FROM expected OR f.fingerprint IS DISTINCT FROM erp_psp_digest(expected)
    OR f.source_sha256 IS DISTINCT FROM erp_psp_digest(f.source_snapshot) THEN
    RAISE EXCEPTION 'Personnel fact typed columns, payload or source fingerprints differ' USING ERRCODE='23514'; END IF;
END$$;""",
    r"""CREATE FUNCTION erp_persfact_source(f payroll_personnel_reporting_facts) RETURNS jsonb LANGUAGE plpgsql AS $$
DECLARE e employees%ROWTYPE; c employment_contracts%ROWTYPE; ev employment_events%ROWTYPE;
  employee_json jsonb; contract_json jsonb:='null'; event_json jsonb:='null';
BEGIN
  SELECT * INTO e FROM employees WHERE company_id=f.company_id AND id=f.employee_id;
  IF e.id IS NULL THEN RAISE EXCEPTION 'Personnel fact employee ownership differs' USING ERRCODE='23514'; END IF;
  employee_json:=jsonb_build_object('id',e.id,'company_id',e.company_id,'tax_number',e.tax_number,
    'first_name',e.first_name,'last_name',e.last_name,'middle_name',e.middle_name,'birth_date',e.birth_date);
  IF f.employment_contract_id IS NOT NULL THEN
    SELECT * INTO c FROM employment_contracts WHERE company_id=f.company_id AND employee_id=f.employee_id AND id=f.employment_contract_id;
    IF c.id IS NULL OR c.status='cancelled' OR f.valid_from<c.start_date OR (c.end_date IS NOT NULL AND f.valid_to>c.end_date) THEN
      RAISE EXCEPTION 'Personnel contract fact must preserve actual employee, active employment and applicability' USING ERRCODE='23514'; END IF;
    contract_json:=jsonb_build_object('id',c.id,'company_id',c.company_id,'employee_id',c.employee_id,'contract_type',c.contract_type,
      'employment_kind',c.employment_kind,'work_arrangement',c.work_arrangement,'start_date',c.start_date,'end_date',c.end_date,'status',c.status);
  END IF;
  IF f.employment_event_id IS NOT NULL THEN
    SELECT * INTO ev FROM employment_events WHERE company_id=f.company_id AND employment_contract_id=f.employment_contract_id AND id=f.employment_event_id;
    IF ev.id IS NULL OR ev.event_type NOT IN ('hire','transfer') OR ev.reversal_of_id IS NOT NULL
      OR ev.effective_date NOT BETWEEN f.valid_from AND f.valid_to
      OR EXISTS(SELECT 1 FROM employment_events r WHERE r.company_id=f.company_id AND r.reversal_of_id=ev.id) THEN
      RAISE EXCEPTION 'Personnel fact needs the exact unreversed native hire or transfer event inside applicability' USING ERRCODE='23514'; END IF;
    event_json:=jsonb_build_object('id',ev.id,'company_id',ev.company_id,'employment_contract_id',ev.employment_contract_id,
      'event_type',ev.event_type,'effective_date',ev.effective_date,'order_number',ev.order_number,'order_date',ev.order_date,'reversal_of_id',ev.reversal_of_id);
  END IF;
  RETURN jsonb_build_object('schema','payroll-personnel-reporting-fact-source-v1','company_id',f.company_id,
    'employee',employee_json,'contract',contract_json,'event',event_json);
END$$;""",
    r"""CREATE FUNCTION erp_persfact_scope_check(f payroll_personnel_reporting_facts) RETURNS void LANGUAGE plpgsql AS $$
DECLARE parent payroll_personnel_reporting_facts%ROWTYPE;
BEGIN
  IF f.supersedes_id IS NULL THEN
    IF f.revision<>1 THEN RAISE EXCEPTION 'Initial personnel fact requires revision one' USING ERRCODE='23514'; END IF;
  ELSE
    SELECT p.* INTO parent FROM payroll_personnel_reporting_facts p
      JOIN payroll_personnel_reporting_fact_reviews r ON r.company_id=p.company_id AND r.fact_id=p.id AND r.decision='approved'
      WHERE p.company_id=f.company_id AND p.id=f.supersedes_id AND p.employee_id=f.employee_id AND p.fact_kind=f.fact_kind
        AND p.employment_contract_id IS NOT DISTINCT FROM f.employment_contract_id;
    IF parent.id IS NULL OR f.revision<>parent.revision+1 OR parent.created_at>f.created_at
      OR EXISTS(SELECT 1 FROM payroll_personnel_reporting_facts child
        LEFT JOIN payroll_personnel_reporting_fact_reviews review ON review.company_id=child.company_id AND review.fact_id=child.id
        WHERE child.company_id=f.company_id AND child.supersedes_id=parent.id AND child.id<>f.id
          AND (review.id IS NULL OR review.decision='approved')) THEN
      RAISE EXCEPTION 'Personnel correction requires current independently approved parent with no competing pending successor' USING ERRCODE='23514'; END IF;
  END IF;
  IF EXISTS(SELECT 1 FROM payroll_personnel_reporting_facts other
    LEFT JOIN payroll_personnel_reporting_fact_reviews review ON review.company_id=other.company_id AND review.fact_id=other.id
    WHERE other.company_id=f.company_id AND other.employee_id=f.employee_id AND other.fact_kind=f.fact_kind
      AND other.employment_contract_id IS NOT DISTINCT FROM f.employment_contract_id AND other.id<>f.id
      AND (f.supersedes_id IS NULL OR other.id<>f.supersedes_id)
      AND other.valid_from<=f.valid_to AND other.valid_to>=f.valid_from
      AND (review.id IS NULL OR (review.decision='approved' AND NOT EXISTS(
        SELECT 1 FROM payroll_personnel_reporting_facts child JOIN payroll_personnel_reporting_fact_reviews cr
          ON cr.company_id=child.company_id AND cr.fact_id=child.id AND cr.decision='approved'
        WHERE child.company_id=other.company_id AND child.supersedes_id=other.id)))) THEN
    RAISE EXCEPTION 'Personnel fact overlaps another current approved or pending fact in its employee/contract scope' USING ERRCODE='23514'; END IF;
END$$;""",
    r"""CREATE FUNCTION erp_persfact_insert() RETURNS trigger LANGUAGE plpgsql AS $$
DECLARE actual_source jsonb;
BEGIN
  PERFORM id FROM companies WHERE id=NEW.company_id FOR UPDATE;
  IF NOT FOUND THEN RAISE EXCEPTION 'Personnel fact company not found' USING ERRCODE='23514'; END IF;
  NEW.created_at:=clock_timestamp();
  PERFORM erp_persfact_payload_check(NEW);
  actual_source:=erp_persfact_source(NEW);
  IF actual_source IS DISTINCT FROM NEW.source_snapshot OR erp_psp_digest(actual_source) IS DISTINCT FROM NEW.source_sha256 THEN
    RAISE EXCEPTION 'Personnel fact source snapshot differs from actual native facts' USING ERRCODE='23514'; END IF;
  PERFORM erp_persfact_scope_check(NEW);
  RETURN NEW;
END$$;""",
    r"""CREATE FUNCTION erp_persfact_review_insert() RETURNS trigger LANGUAGE plpgsql AS $$
DECLARE f payroll_personnel_reporting_facts%ROWTYPE; actual_source jsonb;
BEGIN
  PERFORM id FROM companies WHERE id=NEW.company_id FOR UPDATE;
  IF NOT FOUND THEN RAISE EXCEPTION 'Personnel fact review company not found' USING ERRCODE='23514'; END IF;
  NEW.reviewed_at:=clock_timestamp();
  SELECT * INTO f FROM payroll_personnel_reporting_facts WHERE company_id=NEW.company_id AND id=NEW.fact_id;
  IF f.id IS NULL OR NEW.reviewed_by=f.created_by OR NEW.reviewed_fingerprint IS DISTINCT FROM f.fingerprint
    OR NEW.reviewed_source_sha256 IS DISTINCT FROM f.source_sha256 OR NEW.decision NOT IN ('approved','rejected')
    OR length(btrim(NEW.review_reference)) NOT BETWEEN 10 AND 1000 OR NEW.review_reference<>btrim(NEW.review_reference)
    OR NEW.reviewed_at<f.created_at OR (f.payload#>>'{document,received_on}')::date>NEW.reviewed_at::date THEN
    RAISE EXCEPTION 'Personnel review requires independent actor, exact immutable source and actual document receipt' USING ERRCODE='23514'; END IF;
  PERFORM erp_persfact_payload_check(f);
  IF NEW.decision='approved' THEN
    actual_source:=erp_persfact_source(f);
    IF actual_source IS DISTINCT FROM f.source_snapshot OR erp_psp_digest(actual_source) IS DISTINCT FROM f.source_sha256 THEN
      RAISE EXCEPTION 'Changed native personnel source needs a new request before approval' USING ERRCODE='23514'; END IF;
    PERFORM erp_persfact_scope_check(f);
  END IF;
  RETURN NEW;
END$$;""",
)

_SIGNATURES = ('erp_persfact_text(j jsonb, min_len integer, max_len integer, optional_value boolean)', 'erp_persfact_immutable()', 'erp_persfact_payload_check(f payroll_personnel_reporting_facts)', 'erp_persfact_source(f payroll_personnel_reporting_facts)', 'erp_persfact_scope_check(f payroll_personnel_reporting_facts)', 'erp_persfact_insert()', 'erp_persfact_review_insert()')


def upgrade():
    for statement in (*_TABLE_DDL, *_INDEX_DDL, *_FUNCTIONS):
        op.execute(statement)
    for table, fn in zip(_TABLES, ('erp_persfact_insert', 'erp_persfact_review_insert')):
        op.execute(f'CREATE TRIGGER persfact_insert BEFORE INSERT ON {table} FOR EACH ROW EXECUTE FUNCTION {fn}()')
        op.execute(f'CREATE TRIGGER persfact_immutable BEFORE UPDATE OR DELETE ON {table} FOR EACH ROW EXECUTE FUNCTION erp_persfact_immutable()')
        op.execute(f'CREATE TRIGGER persfact_truncate BEFORE TRUNCATE ON {table} FOR EACH STATEMENT EXECUTE FUNCTION erp_persfact_immutable()')
        op.execute(f'REVOKE ALL ON TABLE {table} FROM PUBLIC')
        op.execute(f'REVOKE UPDATE, DELETE, TRUNCATE, REFERENCES, TRIGGER ON TABLE {table} FROM erp_user')
        op.execute(f'GRANT SELECT, INSERT ON TABLE {table} TO erp_user')
        op.execute(f'GRANT USAGE, SELECT ON SEQUENCE {table}_id_seq TO erp_user')


def downgrade():
    op.execute('LOCK TABLE '+', '.join(_TABLES)+' IN ACCESS EXCLUSIVE MODE')
    existence=' OR '.join('EXISTS(SELECT 1 FROM '+table+')' for table in _TABLES)
    op.execute("DO $$ BEGIN IF "+existence+" THEN RAISE EXCEPTION 'Cannot remove actual personnel documentary or independent review history' USING ERRCODE='23514'; END IF; END $$")
    for table in reversed(_TABLES):
        for trigger in ('persfact_insert','persfact_immutable','persfact_truncate'):
            op.execute(f'DROP TRIGGER {trigger} ON {table}')
    for signature in reversed(_SIGNATURES):
        op.execute('DROP FUNCTION '+signature)
    for table in reversed(_TABLES):
        op.execute('DROP TABLE '+table)

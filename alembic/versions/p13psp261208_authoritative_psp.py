"""Authoritative PSP document/claim and employee-month provenance (scratch).

Revision ID: p13psp261208
Revises: p13taxpol261207

Only an immutable cutover witness is added to old statutory headers; no old
financial values, source requests or statutory lines are rewritten.
"""
from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision = 'p13psp261208'
down_revision = 'p13taxpol261207'
branch_labels = None
depends_on = None
NORMATIVE_VERSION = 'ua-pcu169-2026-retained-20261128-v1'
NORMATIVE_SHA256 = '93eb422cd0eeb3fe3ed07d3f0040bfff73bf64fb5b2f8b6c6297a2f6dab3dd4c'

MODEL_SOURCE_SHA256 = '5b140a90c2dae43c06c759c9e767700a90e32a80b0b3cfc0b1379a08148135e8'
TABLES = ('payroll_psp_documents', 'payroll_psp_claims', 'payroll_psp_claim_reviews', 'payroll_psp_monthly_decisions', 'payroll_calculation_psp_bindings')


def create_native_tables():
    op.create_table('payroll_psp_documents',
        sa.Column('id', sa.Integer, primary_key=True, nullable=False),
        sa.Column('company_id', sa.Integer(), sa.ForeignKey('companies.id'), nullable=False),
        sa.Column('employee_id', sa.Integer, nullable=False),
        sa.Column('document_kind', sa.String(80), nullable=False),
        sa.Column('subject_key', sa.String(100), nullable=False),
        sa.Column('issued_on', sa.Date, nullable=False),
        sa.Column('received_on', sa.Date, nullable=False),
        sa.Column('valid_from', sa.Date, nullable=True),
        sa.Column('valid_to', sa.Date, nullable=True),
        sa.Column('valid_to_reason', sa.String(32), nullable=True),
        sa.Column('document_number', sa.String(150), nullable=True),
        sa.Column('internal_registration_id', sa.String(150), nullable=False),
        sa.Column('source_kind', sa.String(32), nullable=False),
        sa.Column('archive_reference', sa.String(1000), nullable=True),
        sa.Column('content_bytes', sa.LargeBinary, nullable=True),
        sa.Column('content_sha256', sa.String(64), nullable=True),
        sa.Column('content_size', sa.Integer, nullable=True),
        sa.Column('content_media_type', sa.String(100), nullable=True),
        sa.Column('existing_tax_evidence_id', sa.Integer, nullable=True),
        sa.Column('source_evidence_snapshot', postgresql.JSONB(none_as_null=True), nullable=True),
        sa.Column('request_key', sa.String(120), nullable=False),
        sa.Column('fingerprint', sa.String(64), nullable=False),
        sa.Column('created_by', sa.Integer(), sa.ForeignKey('users.id'), nullable=False),
        sa.Column('created_at', sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.UniqueConstraint('company_id', 'id', name='uq_psp_document_company'),
        sa.UniqueConstraint('company_id', 'request_key', name='uq_psp_document_request'),
        sa.UniqueConstraint('company_id', 'internal_registration_id', name='uq_psp_document_registration'),
        sa.ForeignKeyConstraint(['company_id', 'employee_id'], ['employees.company_id', 'employees.id'], name='fk_psp_document_employee'),
        sa.ForeignKeyConstraint(['company_id', 'existing_tax_evidence_id'], ['payroll_employee_tax_evidence.company_id', 'payroll_employee_tax_evidence.id'], name='fk_psp_document_generic_evidence'),
        sa.CheckConstraint('issued_on <= received_on AND (valid_to IS NULL OR valid_from IS NULL OR valid_to >= valid_from)', name='ck_psp_document_dates'),
        sa.CheckConstraint("valid_to_reason IS NULL OR (valid_to IS NOT NULL AND valid_to_reason IN ('age18','review_due','status_loss','other'))", name='ck_psp_document_expiry_reason'),
        sa.CheckConstraint('length(trim(subject_key)) > 0 AND length(trim(internal_registration_id)) > 0 AND length(trim(request_key)) > 0', name='ck_psp_document_identifiers'),
        sa.CheckConstraint("fingerprint ~ '^[0-9a-f]{64}$' AND (content_sha256 IS NULL OR content_sha256 ~ '^[0-9a-f]{64}$')", name='ck_psp_document_hashes'),
        sa.CheckConstraint("(source_kind='uploaded_copy' AND content_bytes IS NOT NULL AND octet_length(content_bytes) BETWEEN 1 AND 8388608 AND content_size=octet_length(content_bytes) AND content_sha256 IS NOT NULL AND content_media_type IS NOT NULL AND archive_reference IS NULL AND existing_tax_evidence_id IS NULL AND source_evidence_snapshot IS NULL) OR (source_kind='paper_archive' AND length(trim(archive_reference))>=8 AND content_bytes IS NULL AND content_sha256 IS NULL AND content_size IS NULL AND content_media_type IS NULL AND existing_tax_evidence_id IS NULL AND source_evidence_snapshot IS NULL) OR (source_kind='existing_tax_evidence' AND existing_tax_evidence_id IS NOT NULL AND source_evidence_snapshot IS NOT NULL AND content_bytes IS NULL AND content_sha256 IS NULL AND content_size IS NULL AND content_media_type IS NULL AND archive_reference IS NULL)", name='ck_psp_document_source'))
    op.create_table('payroll_psp_claims',
        sa.Column('id', sa.Integer, primary_key=True, nullable=False),
        sa.Column('company_id', sa.Integer(), sa.ForeignKey('companies.id'), nullable=False),
        sa.Column('employee_id', sa.Integer, nullable=False),
        sa.Column('revision', sa.Integer, nullable=False),
        sa.Column('supersedes_id', sa.Integer, nullable=True),
        sa.Column('received_on', sa.Date, nullable=False),
        sa.Column('event_kind', sa.String(32), nullable=False),
        sa.Column('payload', postgresql.JSONB, nullable=False),
        sa.Column('request_key', sa.String(120), nullable=False),
        sa.Column('fingerprint', sa.String(64), nullable=False),
        sa.Column('created_by', sa.Integer(), sa.ForeignKey('users.id'), nullable=False),
        sa.Column('created_at', sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.UniqueConstraint('company_id', 'id', name='uq_psp_claim_company'),
        sa.UniqueConstraint('company_id', 'request_key', name='uq_psp_claim_request'),
        sa.UniqueConstraint('company_id', 'employee_id', 'revision', name='uq_psp_claim_revision'),
        sa.ForeignKeyConstraint(['company_id', 'employee_id'], ['employees.company_id', 'employees.id'], name='fk_psp_claim_employee'),
        sa.ForeignKeyConstraint(['company_id', 'supersedes_id'], ['payroll_psp_claims.company_id', 'payroll_psp_claims.id'], name='fk_psp_claim_parent'),
        sa.CheckConstraint('revision > 0 AND (supersedes_id IS NULL OR supersedes_id <> id)', name='ck_psp_claim_revision'),
        sa.CheckConstraint("fingerprint ~ '^[0-9a-f]{64}$' AND length(trim(request_key)) > 0 AND jsonb_typeof(payload)='object'", name='ck_psp_claim_payload'),
        sa.CheckConstraint("event_kind IN ('application','change','withdrawal','status_event','violation_notice','restoration_evidence')", name='ck_psp_claim_event'))
    op.create_table('payroll_psp_claim_reviews',
        sa.Column('id', sa.Integer, primary_key=True, nullable=False),
        sa.Column('company_id', sa.Integer(), sa.ForeignKey('companies.id'), nullable=False),
        sa.Column('claim_id', sa.Integer, nullable=False),
        sa.Column('decision', sa.String(16), nullable=False),
        sa.Column('review_month', sa.Date, nullable=False),
        sa.Column('reviewed_fingerprint', sa.String(64), nullable=False),
        sa.Column('document_manifest', postgresql.JSONB, nullable=False),
        sa.Column('document_manifest_sha256', sa.String(64), nullable=False),
        sa.Column('normative_version', sa.String(150), nullable=False),
        sa.Column('normative_manifest_sha256', sa.String(64), nullable=False),
        sa.Column('review_reference', sa.String(1000), nullable=False),
        sa.Column('reviewed_by', sa.Integer(), sa.ForeignKey('users.id'), nullable=False),
        sa.Column('reviewed_at', sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.UniqueConstraint('company_id', 'id', name='uq_psp_review_company'),
        sa.UniqueConstraint('company_id', 'claim_id', name='uq_psp_review_claim'),
        sa.ForeignKeyConstraint(['company_id', 'claim_id'], ['payroll_psp_claims.company_id', 'payroll_psp_claims.id'], name='fk_psp_review_claim'),
        sa.CheckConstraint("decision IN ('approved','rejected') AND extract(day from review_month)=1", name='ck_psp_review_decision'),
        sa.CheckConstraint("reviewed_fingerprint ~ '^[0-9a-f]{64}$' AND document_manifest_sha256 ~ '^[0-9a-f]{64}$' AND normative_manifest_sha256 ~ '^[0-9a-f]{64}$'", name='ck_psp_review_hashes'),
        sa.CheckConstraint("length(trim(review_reference)) >= 10 AND jsonb_typeof(document_manifest)='object'", name='ck_psp_review_reference'))
    op.create_table('payroll_psp_monthly_decisions',
        sa.Column('id', sa.Integer, primary_key=True, nullable=False),
        sa.Column('company_id', sa.Integer(), sa.ForeignKey('companies.id'), nullable=False),
        sa.Column('employee_id', sa.Integer, nullable=False),
        sa.Column('payroll_period_id', sa.Integer, nullable=False),
        sa.Column('income_month', sa.Date, nullable=False),
        sa.Column('source_scope_sha256', sa.String(64), nullable=False),
        sa.Column('source_snapshot', postgresql.JSONB, nullable=False),
        sa.Column('decision', postgresql.JSONB, nullable=False),
        sa.Column('decision_sha256', sa.String(64), nullable=False),
        sa.Column('normative_version', sa.String(150), nullable=False),
        sa.Column('normative_manifest_sha256', sa.String(64), nullable=False),
        sa.Column('created_by', sa.Integer(), sa.ForeignKey('users.id'), nullable=False),
        sa.Column('created_at', sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column('creation_xid', sa.BigInteger, nullable=False, server_default=sa.text('txid_current()')),
        sa.UniqueConstraint('company_id', 'id', name='uq_psp_decision_company'),
        sa.UniqueConstraint('company_id', 'employee_id', 'income_month', 'source_scope_sha256', name='uq_psp_decision_source'),
        sa.ForeignKeyConstraint(['company_id', 'employee_id'], ['employees.company_id', 'employees.id'], name='fk_psp_decision_employee'),
        sa.ForeignKeyConstraint(['company_id', 'payroll_period_id'], ['payroll_periods.company_id', 'payroll_periods.id'], name='fk_psp_decision_period'),
        sa.CheckConstraint("extract(day from income_month)=1 AND jsonb_typeof(source_snapshot)='object' AND jsonb_typeof(decision)='object'", name='ck_psp_decision_payload'),
        sa.CheckConstraint("source_scope_sha256 ~ '^[0-9a-f]{64}$' AND decision_sha256 ~ '^[0-9a-f]{64}$' AND normative_manifest_sha256 ~ '^[0-9a-f]{64}$'", name='ck_psp_decision_hashes'))
    op.create_table('payroll_calculation_psp_bindings',
        sa.Column('id', sa.Integer, primary_key=True, nullable=False),
        sa.Column('company_id', sa.Integer(), sa.ForeignKey('companies.id'), nullable=False),
        sa.Column('calculation_id', sa.Integer, nullable=False),
        sa.Column('decision_id', sa.Integer, nullable=False),
        sa.UniqueConstraint('company_id', 'id', name='uq_psp_binding_company'),
        sa.UniqueConstraint('company_id', 'calculation_id', name='uq_psp_binding_calculation'),
        sa.ForeignKeyConstraint(['company_id', 'calculation_id'], ['payroll_calculations.company_id', 'payroll_calculations.id'], name='fk_psp_binding_calculation'),
        sa.ForeignKeyConstraint(['company_id', 'decision_id'], ['payroll_psp_monthly_decisions.company_id', 'payroll_psp_monthly_decisions.id'], name='fk_psp_binding_decision'))


def add_native_provenance_fields():
    op.add_column('payroll_statutory_results', sa.Column('psp_legacy_accepted', sa.Boolean(), nullable=False, server_default=sa.true()))
    op.alter_column('payroll_statutory_results', 'psp_legacy_accepted', server_default=sa.false())
    op.add_column('payroll_statutory_result_lines', sa.Column('source_psp_decision_id', sa.Integer(), nullable=True))
    op.create_foreign_key('fk_psrl_psp_decision', 'payroll_statutory_result_lines', 'payroll_psp_monthly_decisions', ['company_id','source_psp_decision_id'], ['company_id','id'])
    op.create_check_constraint('ck_psrl_psp_component', 'payroll_statutory_result_lines', "source_psp_decision_id IS NULL OR component='personal_income_tax'")


# Runtime SQL and upgrade/downgrade are assembled only after all guard sections
# and the versioned tax-source compatibility contract have been completed.
_FUNCTIONS = r"""
CREATE FUNCTION erp_psp_digest(j jsonb) RETURNS text LANGUAGE sql IMMUTABLE STRICT AS $$
  SELECT encode(sha256(convert_to(erp_tax_policy_canonical(j),'UTF8')),'hex')
$$;

CREATE FUNCTION erp_psp_keys(j jsonb, allowed text[]) RETURNS boolean LANGUAGE sql IMMUTABLE AS $$
  SELECT jsonb_typeof(j)='object' AND (SELECT count(*) FROM jsonb_object_keys(j))=cardinality(allowed)
    AND NOT EXISTS (SELECT 1 FROM jsonb_object_keys(j) k WHERE NOT k=ANY(allowed))
$$;

CREATE FUNCTION erp_psp_document_body(d payroll_psp_documents) RETURNS jsonb LANGUAGE sql IMMUTABLE STRICT AS $$
  SELECT jsonb_build_object('company_id',d.company_id,'employee_id',d.employee_id,
    'data',jsonb_build_object('request_key',d.request_key,'document_kind',d.document_kind,'subject_key',d.subject_key,
      'issued_on',d.issued_on,'received_on',d.received_on,'valid_from',d.valid_from,'valid_to',d.valid_to,
      'valid_to_reason',d.valid_to_reason,'document_number',d.document_number,'internal_registration_id',d.internal_registration_id,
      'source_kind',d.source_kind,'archive_reference',d.archive_reference,'content_media_type',d.content_media_type,
      'existing_tax_evidence_id',d.existing_tax_evidence_id),
    'content_sha256',d.content_sha256,'content_size',d.content_size,'source_evidence_snapshot',d.source_evidence_snapshot)
$$;

CREATE FUNCTION erp_psp_document_check(d payroll_psp_documents) RETURNS void LANGUAGE plpgsql AS $$
DECLARE e payroll_employee_tax_evidence%ROWTYPE;
BEGIN
  IF d.document_kind NOT IN ('application','birth_or_parentage_or_foreign_age','guardianship_order','passport',
    'marriage_certificate','spouse_death_certificate','child_under16_moh_conclusion','child_pension_certificate','child16_18_msec',
    'chornobyl_qualified_certificate_or_award','study_and_no_budget_scholarship_certificate','adult_disability_pension_certificate',
    'adult_msec','expert_team_extract_unverified_psp_admissibility','president_human_rights_scholarship_act',
    'competent_combat_certificate','qualified_award_book_or_competent_certificate','wwii_rear_work_certificate',
    'competent_persecution_or_rehabilitation_certificate','nazi_persecution_victim_certificate',
    'competent_forced_removal_certificate','competent_blockade_presence_certificate') THEN
    RAISE EXCEPTION 'Unknown native PSP document classification' USING ERRCODE='23514';
  END IF;
  IF d.source_kind='uploaded_copy' THEN
    IF d.content_bytes IS NULL OR octet_length(d.content_bytes) NOT BETWEEN 1 AND 8388608
      OR d.content_size IS DISTINCT FROM octet_length(d.content_bytes)
      OR d.content_sha256 IS DISTINCT FROM encode(sha256(d.content_bytes),'hex')
      OR d.content_media_type IS NULL OR d.content_media_type NOT IN ('application/pdf','image/png','image/jpeg','text/plain') THEN
      RAISE EXCEPTION 'PSP uploaded content requires exact bytes, size, hash and allowed media type' USING ERRCODE='23514';
    END IF;
    IF (d.content_media_type='application/pdf' AND substring(d.content_bytes from 1 for 5)<>decode('255044462d','hex'))
      OR (d.content_media_type='image/png' AND substring(d.content_bytes from 1 for 8)<>decode('89504e470d0a1a0a','hex'))
      OR (d.content_media_type='image/jpeg' AND substring(d.content_bytes from 1 for 3)<>decode('ffd8ff','hex'))
      OR (d.content_media_type='text/plain' AND convert_from(d.content_bytes,'UTF8') !~ '[^[:space:]]') THEN
      RAISE EXCEPTION 'PSP content does not match the declared document format' USING ERRCODE='23514';
    END IF;
  ELSIF d.source_kind='paper_archive' THEN
    IF d.archive_reference IS NULL OR length(trim(d.archive_reference))<8 THEN
      RAISE EXCEPTION 'PSP paper evidence requires its actual archive reference' USING ERRCODE='23514';
    END IF;
  ELSIF d.source_kind='existing_tax_evidence' THEN
    SELECT * INTO e FROM payroll_employee_tax_evidence WHERE company_id=d.company_id AND employee_id=d.employee_id AND id=d.existing_tax_evidence_id;
    IF e.id IS NULL OR e.verification_status<>'verified' OR e.verified_by IS NULL OR e.verified_at IS NULL OR e.verified_by=e.created_by
      OR (e.issued_on,e.valid_from,e.valid_to,e.document_number) IS DISTINCT FROM (d.issued_on,d.valid_from,d.valid_to,d.document_number)
      OR to_jsonb(e) IS DISTINCT FROM to_jsonb(jsonb_populate_record(NULL::payroll_employee_tax_evidence,d.source_evidence_snapshot)) THEN
      RAISE EXCEPTION 'PSP linked generic evidence must preserve exact independently verified native facts' USING ERRCODE='23514';
    END IF;
  ELSE RAISE EXCEPTION 'Unknown PSP document source' USING ERRCODE='23514'; END IF;
  IF erp_psp_digest(erp_psp_document_body(d)) IS DISTINCT FROM d.fingerprint THEN
    RAISE EXCEPTION 'PSP document metadata fingerprint does not match actual evidence' USING ERRCODE='23514';
  END IF;
END $$;

CREATE FUNCTION erp_psp_document_insert() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
  PERFORM id FROM companies WHERE id=NEW.company_id FOR UPDATE;
  PERFORM erp_psp_document_check(NEW);
  RETURN NEW;
END $$;

CREATE FUNCTION erp_psp_claim_manifest(c payroll_psp_claims) RETURNS jsonb LANGUAGE plpgsql AS $$
DECLARE f jsonb:=c.payload#>'{data,facts}'; ids integer[]; actual integer[]; d payroll_psp_documents%ROWTYPE; documents jsonb:='[]';
BEGIN
  IF c.payload->>'schema' IS DISTINCT FROM 'psp-claim-facts-v1'
    OR NOT erp_psp_keys(c.payload,ARRAY['schema','data','document_manifest','document_manifest_sha256'])
    OR NOT erp_psp_keys(c.payload->'data',ARRAY['request_key','supersedes_id','received_on','event_kind','facts'])
    OR NOT erp_psp_keys(f,ARRAY['application_document_id','employer_elected','grounds','children','threshold_multiplier_elected','other_parent_not_using_multiplier','prohibited_simultaneous_budget_income','events'])
    OR jsonb_typeof(f->'grounds') IS DISTINCT FROM 'array' OR jsonb_typeof(f->'children') IS DISTINCT FROM 'array'
    OR jsonb_typeof(f->'events') IS DISTINCT FROM 'array'
    OR jsonb_array_length(f->'grounds') NOT BETWEEN 1 AND 14
    OR (c.payload#>>'{data,supersedes_id}')::integer IS DISTINCT FROM c.supersedes_id
    OR c.payload#>>'{data,received_on}' IS DISTINCT FROM c.received_on::text
    OR c.payload#>>'{data,event_kind}' IS DISTINCT FROM c.event_kind
    OR c.payload#>>'{data,request_key}' IS DISTINCT FROM c.request_key
    OR erp_psp_digest(c.payload) IS DISTINCT FROM c.fingerprint THEN
    RAISE EXCEPTION 'PSP claim payload or source fingerprint is inconsistent' USING ERRCODE='23514';
  END IF;
  SELECT array_agg(DISTINCT id ORDER BY id) INTO ids FROM (
    SELECT (f->>'application_document_id')::integer AS id
    UNION ALL SELECT doc_id.value::integer FROM jsonb_array_elements(f->'grounds') g CROSS JOIN LATERAL jsonb_array_elements_text(g->'document_ids') AS doc_id(value)
    UNION ALL SELECT doc_id.value::integer FROM jsonb_array_elements(f->'children') ch CROSS JOIN LATERAL jsonb_array_elements_text(ch->'document_ids') AS doc_id(value)
    UNION ALL SELECT doc_id.value::integer FROM jsonb_array_elements(f->'events') ev CROSS JOIN LATERAL jsonb_array_elements_text(ev->'document_ids') AS doc_id(value)) all_ids;
  IF ids IS NULL OR array_position(ids,NULL) IS NOT NULL OR EXISTS (SELECT 1 FROM unnest(ids) i WHERE i<=0) THEN
    RAISE EXCEPTION 'PSP document membership must contain native positive IDs' USING ERRCODE='23514';
  END IF;
  SELECT array_agg(id ORDER BY id) INTO actual FROM payroll_psp_documents WHERE company_id=c.company_id AND employee_id=c.employee_id AND id=ANY(ids);
  IF actual IS DISTINCT FROM ids THEN RAISE EXCEPTION 'PSP documents belong to another employee or are missing' USING ERRCODE='23514'; END IF;
  FOR d IN SELECT * FROM payroll_psp_documents WHERE company_id=c.company_id AND id=ANY(ids) ORDER BY id LOOP
    PERFORM erp_psp_document_check(d);
    documents:=documents||jsonb_build_array(jsonb_build_object('id',d.id,'fingerprint',d.fingerprint,'body',erp_psp_document_body(d)));
  END LOOP;
  RETURN jsonb_build_object('schema','psp-document-manifest-v1','company_id',c.company_id,'employee_id',c.employee_id,'documents',documents);
END $$;

CREATE FUNCTION erp_psp_claim_insert() RETURNS trigger LANGUAGE plpgsql AS $$
DECLARE previous payroll_psp_claims%ROWTYPE; manifest jsonb; next_revision integer;
BEGIN
  PERFORM id FROM companies WHERE id=NEW.company_id FOR UPDATE;
  manifest:=erp_psp_claim_manifest(NEW);
  PERFORM erp_psp_facts_check(NEW);
  IF manifest IS DISTINCT FROM NEW.payload->'document_manifest' OR erp_psp_digest(manifest) IS DISTINCT FROM NEW.payload->>'document_manifest_sha256' THEN
    RAISE EXCEPTION 'PSP claim documents differ from exact immutable source manifest' USING ERRCODE='23514';
  END IF;
  SELECT c.* INTO previous FROM payroll_psp_claims c JOIN payroll_psp_claim_reviews r ON r.company_id=c.company_id AND r.claim_id=c.id AND r.decision='approved'
    WHERE c.company_id=NEW.company_id AND c.employee_id=NEW.employee_id ORDER BY c.revision DESC LIMIT 1;
  SELECT coalesce(max(revision),0)+1 INTO next_revision FROM payroll_psp_claims WHERE company_id=NEW.company_id AND employee_id=NEW.employee_id;
  IF NEW.revision<>next_revision OR NEW.supersedes_id IS DISTINCT FROM previous.id
    OR (previous.id IS NULL AND NEW.event_kind<>'application') OR (previous.id IS NOT NULL AND NEW.received_on<previous.received_on) THEN
    RAISE EXCEPTION 'PSP claim must follow the exact latest approved facts and receipt chronology' USING ERRCODE='23514';
  END IF;
  IF previous.id IS NOT NULL THEN PERFORM erp_psp_event_extension(previous.payload->'data',NEW.payload->'data'); END IF;
  RETURN NEW;
END $$;

CREATE FUNCTION erp_psp_document_set(co integer, emp integer, ids jsonb, subject text, end_day date,
  requirements jsonb, loss_month boolean DEFAULT false, birthday18 date DEFAULT NULL)
RETURNS jsonb LANGUAGE plpgsql AS $$
DECLARE alternatives jsonb; chosen text; result jsonb:='[]';
BEGIN
  IF jsonb_typeof(ids) IS DISTINCT FROM 'array' OR EXISTS (
    SELECT 1 FROM jsonb_array_elements_text(ids) i WHERE NOT EXISTS (
      SELECT 1 FROM payroll_psp_documents d WHERE d.company_id=co AND d.employee_id=emp AND d.id=i::integer AND d.subject_key=subject))
    OR jsonb_array_length(ids)<>(SELECT count(DISTINCT value) FROM jsonb_array_elements_text(ids)) THEN
    RAISE EXCEPTION 'PSP document subject, ownership or membership mismatch' USING ERRCODE='23514';
  END IF;
  FOR alternatives IN SELECT value FROM jsonb_array_elements(requirements) LOOP
    IF NOT EXISTS (SELECT 1 FROM payroll_psp_documents d WHERE d.company_id=co AND d.employee_id=emp
      AND ids @> jsonb_build_array(d.id) AND alternatives @> jsonb_build_array(d.document_kind)) THEN
      RAISE EXCEPTION 'PSP required documentary category missing or unverified' USING ERRCODE='23514';
    END IF;
    IF NOT EXISTS (SELECT 1 FROM payroll_psp_documents d WHERE d.company_id=co AND d.employee_id=emp
      AND ids @> jsonb_build_array(d.id) AND alternatives @> jsonb_build_array(d.document_kind)
      AND d.received_on<=end_day AND (d.valid_from IS NULL OR d.valid_from<=end_day)) THEN RETURN NULL; END IF;
    SELECT d.id::text INTO chosen FROM payroll_psp_documents d WHERE d.company_id=co AND d.employee_id=emp
      AND ids @> jsonb_build_array(d.id) AND alternatives @> jsonb_build_array(d.document_kind)
      AND d.received_on<=end_day AND (d.valid_from IS NULL OR d.valid_from<=end_day)
      AND (d.valid_to IS NULL OR d.valid_to>=end_day
        OR (loss_month AND date_trunc('month',d.valid_to)=date_trunc('month',end_day))
        OR (birthday18 IS NOT NULL AND extract(year FROM birthday18)=extract(year FROM end_day)
          AND birthday18<=end_day AND d.valid_to>=birthday18 AND d.valid_to_reason='age18'
          AND (d.valid_from IS NULL OR d.valid_from<=birthday18)))
      ORDER BY d.received_on,d.id::text COLLATE "C" LIMIT 1;
    IF chosen IS NULL THEN RAISE EXCEPTION 'PSP document expiry needs verified status event or renewed proof' USING ERRCODE='23514'; END IF;
    result:=result||jsonb_build_array(chosen);
  END LOOP;
  RETURN (SELECT coalesce(jsonb_agg(DISTINCT value ORDER BY value),'[]') FROM jsonb_array_elements(result));
END $$;

CREATE FUNCTION erp_psp_candidate(category text, wage numeric, entitlement numeric DEFAULT 0,
  income_limit numeric DEFAULT 4660, reason text DEFAULT 'ELIGIBLE', children jsonb DEFAULT '[]', documents jsonb DEFAULT '[]')
RETURNS jsonb LANGUAGE sql IMMUTABLE AS $$
  SELECT jsonb_build_object('key',category,'categories',jsonb_build_array(category),'entitlement',entitlement,
    'income_limit',income_limit,'applicable',reason='ELIGIBLE' AND wage<=income_limit,
    'reason',CASE WHEN reason='ELIGIBLE' AND wage>income_limit THEN 'INCOME_ABOVE_LIMIT' ELSE reason END,
    'child_keys',children,'document_ids',documents)
$$;

CREATE FUNCTION erp_psp_ground(co integer, emp integer, facts jsonb, ground jsonb, month_day date, wage numeric)
RETURNS jsonb LANGUAGE plpgsql AS $$
DECLARE category text:=ground->>'category'; end_day date:=(month_day+interval '1 month - 1 day')::date;
  event jsonb; child jsonb; requirements jsonb; doc_ids jsonb; all_docs jsonb:='[]'; keys jsonb:='[]';
  child_key text; child_count integer:=0; wanted jsonb:=ground->'child_keys'; relation text; status text:=ground->>'status';
  loss_month boolean:=false; birthday16 date; birthday18 date; factor numeric; lim numeric:=4660; required_status text[];
BEGIN
  IF category NOT IN ('base','children_two_plus','single_parent_child','disabled_child','chornobyl_1_2','student_no_budget_stipend',
    'disability_i_ii','lifelong_human_rights_scholar','combat_abroad','highest_awards','wwii_or_disabled_combat_abroad',
    'nazi_persecution_or_rehabilitated','forced_removal','leningrad_blockade') OR category IS NULL THEN
    RAISE EXCEPTION 'Unknown PSP category' USING ERRCODE='23514';
  END IF;
  IF (ground->>'began_on')::date>end_day THEN RETURN erp_psp_candidate(category,wage,reason=>'STATUS_NOT_STARTED'); END IF;
  FOR event IN SELECT value FROM jsonb_array_elements(facts->'events') WHERE value->>'kind'='status_lost' AND value->>'category'=category LOOP
    IF category IN ('base','children_two_plus','single_parent_child','disabled_child') THEN
      RAISE EXCEPTION 'Unclassified PSP status-loss rule' USING ERRCODE='23514';
    END IF;
    IF date_trunc('month',(event->>'occurred_on')::date)<month_day THEN
      RETURN erp_psp_candidate(category,wage,reason=>'STATUS_LOST_PREVIOUS_MONTH');
    END IF;
    loss_month:=loss_month OR date_trunc('month',(event->>'occurred_on')::date)=month_day;
  END LOOP;
  IF category='base' THEN RETURN erp_psp_candidate(category,wage,1664); END IF;
  IF category IN ('children_two_plus','single_parent_child','disabled_child') THEN
    IF wanted='[]'::jsonb THEN SELECT coalesce(jsonb_agg(value->>'key' ORDER BY ord),'[]') INTO wanted
      FROM jsonb_array_elements(facts->'children') WITH ORDINALITY t(value,ord); END IF;
    IF jsonb_array_length(wanted)<>(SELECT count(DISTINCT value) FROM jsonb_array_elements_text(wanted))
      OR EXISTS (SELECT 1 FROM jsonb_array_elements_text(wanted) k WHERE NOT EXISTS (
        SELECT 1 FROM jsonb_array_elements(facts->'children') c WHERE c->>'key'=k)) THEN
      RAISE EXCEPTION 'Invalid PSP child membership' USING ERRCODE='23514';
    END IF;
    FOR child IN SELECT value FROM jsonb_array_elements(facts->'children') WHERE wanted @> jsonb_build_array(value->>'key') LOOP
      child_key:=child->>'key'; relation:=child->>'relationship';
      IF relation IS NULL OR relation NOT IN ('parent','guardian','trustee') THEN RAISE EXCEPTION 'Unclassified child relationship' USING ERRCODE='23514'; END IF;
      IF NOT (child->>'was_maintained_in_eligible_period')::boolean OR (child->>'born_on')::date>end_day
        OR extract(year FROM (child->>'born_on')::date)+18<extract(year FROM month_day)
        OR (category='disabled_child' AND NOT (child->>'disabled_during_eligible_period')::boolean) THEN CONTINUE; END IF;
      IF EXISTS (SELECT 1 FROM jsonb_array_elements(facts->'events') e WHERE e->>'subject_key'=child_key
        AND date_trunc('month',(e->>'occurred_on')::date)<=month_day
        AND ((e->>'kind'='child_death' AND extract(year FROM (e->>'occurred_on')::date)<extract(year FROM month_day))
          OR e->>'kind' IN ('parent_rights_lost','child_state_maintenance','child_cadet_state_maintenance'))) THEN CONTINUE; END IF;
      IF category='disabled_child' AND EXISTS (SELECT 1 FROM jsonb_array_elements(facts->'events') e
        WHERE e->>'subject_key'=child_key AND e->>'kind'='child_disability_ended' AND date_trunc('month',(e->>'occurred_on')::date)<=month_day) THEN
        RAISE EXCEPTION 'Unclassified child disability end month' USING ERRCODE='23514';
      END IF;
      requirements:='[["birth_or_parentage_or_foreign_age"]]';
      IF relation IN ('guardian','trustee') THEN requirements:=requirements||'[["guardianship_order"]]'::jsonb; END IF;
      IF category='disabled_child' THEN
        birthday16:=((child->>'born_on')::date+interval '16 years')::date;
        IF date_trunc('month',birthday16)=month_day AND extract(day FROM birthday16)<>1 THEN
          RAISE EXCEPTION 'Unverified midmonth child medical transition' USING ERRCODE='23514';
        END IF;
        requirements:=requirements||CASE WHEN end_day<birthday16 THEN '[["child_under16_moh_conclusion"]]'::jsonb
          ELSE '[["child_pension_certificate","child16_18_msec"]]'::jsonb END;
      END IF;
      birthday18:=((child->>'born_on')::date+interval '18 years')::date;
      doc_ids:=erp_psp_document_set(co,emp,child->'document_ids',child_key,end_day,requirements,false,birthday18);
      IF doc_ids IS NULL THEN CONTINUE; END IF;
      keys:=keys||jsonb_build_array(child_key); all_docs:=all_docs||doc_ids; child_count:=child_count+1;
    END LOOP;
    IF category='children_two_plus' AND child_count<2 THEN RETURN erp_psp_candidate(category,wage,reason=>'FEWER_THAN_TWO_ELIGIBLE_CHILDREN'); END IF;
    IF child_count=0 THEN RETURN erp_psp_candidate(category,wage,reason=>'NO_ELIGIBLE_CHILDREN'); END IF;
    IF category='single_parent_child' THEN
      IF status IS NULL OR status NOT IN ('single_mother','single_father','widow','widower','guardian','trustee') THEN
        RETURN erp_psp_candidate(category,wage,reason=>'SINGLE_PARENT_STATUS_NOT_CONFIRMED'); END IF;
      IF ground->>'not_in_registered_marriage' IS NULL THEN RAISE EXCEPTION 'Marital status fact required' USING ERRCODE='23514'; END IF;
      IF NOT (ground->>'not_in_registered_marriage')::boolean THEN
        IF status IN ('widow','widower') THEN RAISE EXCEPTION 'Unclassified remarriage cessation month' USING ERRCODE='23514'; END IF;
        RETURN erp_psp_candidate(category,wage,reason=>'REGISTERED_MARRIAGE_EXCLUDES_SINGLE_PARENT_STATUS');
      END IF;
      IF EXISTS (SELECT 1 FROM jsonb_array_elements(facts->'children') c WHERE keys @> jsonb_build_array(c->>'key')
        AND c->>'relationship' IS DISTINCT FROM CASE WHEN status IN ('guardian','trustee') THEN status ELSE 'parent' END)
        OR EXISTS (SELECT 1 FROM jsonb_array_elements(facts->'events') e WHERE e->>'kind'='remarriage' AND date_trunc('month',(e->>'occurred_on')::date)<=month_day) THEN
        RAISE EXCEPTION 'Single-parent relationship or remarriage requires factual resolution' USING ERRCODE='23514';
      END IF;
      requirements:='[["passport"]]';
      IF status IN ('widow','widower') THEN requirements:=requirements||'[["marriage_certificate"],["spouse_death_certificate"]]'::jsonb; END IF;
      doc_ids:=erp_psp_document_set(co,emp,ground->'document_ids','employee',end_day,requirements);
      IF doc_ids IS NULL THEN RETURN erp_psp_candidate(category,wage,reason=>'REQUIRED_DOCUMENTS_NOT_RECEIVED'); END IF;
      all_docs:=all_docs||doc_ids;
    END IF;
    IF (facts->>'threshold_multiplier_elected')::boolean THEN lim:=4660*child_count; END IF;
    factor:=CASE WHEN category='children_two_plus' THEN 1 ELSE 1.5 END;
    RETURN erp_psp_candidate(category,wage,1664*factor*child_count,lim,'ELIGIBLE',
      (SELECT jsonb_agg(value ORDER BY value) FROM jsonb_array_elements(keys)),
      (SELECT coalesce(jsonb_agg(DISTINCT value ORDER BY value),'[]') FROM jsonb_array_elements(all_docs)));
  END IF;
  required_status:=CASE category
    WHEN 'chornobyl_1_2' THEN ARRAY['category_1','category_2','qualified_presidium_award']
    WHEN 'student_no_budget_stipend' THEN ARRAY['student_no_budget_scholarship']
    WHEN 'disability_i_ii' THEN ARRAY['group_i','group_ii']
    WHEN 'lifelong_human_rights_scholar' THEN ARRAY['presidential_lifelong_human_rights_scholarship']
    WHEN 'combat_abroad' THEN ARRAY['combat_abroad_after_wwii_law3551']
    WHEN 'highest_awards' THEN ARRAY['hero_ukraine','hero_ussr','hero_socialist_labour','full_glory_order','full_labour_glory_order','four_or_more_courage_medals']
    WHEN 'wwii_or_disabled_combat_abroad' THEN ARRAY['wwii_combat','wwii_rear','combat_abroad_after_wwii_disability_i','combat_abroad_after_wwii_disability_ii']
    WHEN 'nazi_persecution_or_rehabilitated' THEN ARRAY['concentration_camp_or_ghetto','wartime_forced_detention','repressed','rehabilitated']
    WHEN 'forced_removal' THEN ARRAY['wwii_ussr_forced_removal_qualified_destination']
    WHEN 'leningrad_blockade' THEN ARRAY['leningrad_19410908_19440127'] END;
  IF status IS NULL OR NOT status=ANY(required_status) THEN RETURN erp_psp_candidate(category,wage,reason=>'CATEGORY_STATUS_NOT_CONFIRMED'); END IF;
  requirements:=CASE category
    WHEN 'chornobyl_1_2' THEN '[["chornobyl_qualified_certificate_or_award"]]'::jsonb
    WHEN 'student_no_budget_stipend' THEN '[["study_and_no_budget_scholarship_certificate"]]'::jsonb
    WHEN 'disability_i_ii' THEN '[["adult_disability_pension_certificate","adult_msec"]]'::jsonb
    WHEN 'lifelong_human_rights_scholar' THEN '[["president_human_rights_scholarship_act"]]'::jsonb
    WHEN 'combat_abroad' THEN '[["competent_combat_certificate"]]'::jsonb
    WHEN 'highest_awards' THEN '[["qualified_award_book_or_competent_certificate"]]'::jsonb
    WHEN 'wwii_or_disabled_combat_abroad' THEN CASE WHEN status='wwii_rear' THEN '[["wwii_rear_work_certificate"]]'::jsonb ELSE '[["competent_combat_certificate"]]'::jsonb END
    WHEN 'nazi_persecution_or_rehabilitated' THEN CASE WHEN status='wartime_forced_detention' THEN '[["nazi_persecution_victim_certificate"]]'::jsonb ELSE '[["competent_persecution_or_rehabilitation_certificate"]]'::jsonb END
    WHEN 'forced_removal' THEN '[["competent_forced_removal_certificate","nazi_persecution_victim_certificate"]]'::jsonb
    WHEN 'leningrad_blockade' THEN '[["competent_blockade_presence_certificate"]]'::jsonb END;
  IF category='wwii_or_disabled_combat_abroad' AND status LIKE 'combat_abroad%' THEN
    requirements:=requirements||'[["adult_disability_pension_certificate","adult_msec"]]'::jsonb; END IF;
  doc_ids:=erp_psp_document_set(co,emp,ground->'document_ids','employee',end_day,requirements,loss_month);
  IF doc_ids IS NULL THEN RETURN erp_psp_candidate(category,wage,reason=>'REQUIRED_DOCUMENTS_NOT_RECEIVED'); END IF;
  factor:=CASE WHEN category IN ('chornobyl_1_2','student_no_budget_stipend','disability_i_ii','lifelong_human_rights_scholar','combat_abroad') THEN 1.5 ELSE 2 END;
  RETURN erp_psp_candidate(category,wage,1664*factor,documents=>doc_ids);
END $$;

CREATE FUNCTION erp_psp_entitlement(co integer, emp integer, facts jsonb, month_day date, wage numeric, income_ids jsonb)
RETURNS jsonb LANGUAGE plpgsql AS $$
DECLARE end_day date:=(month_day+interval '1 month - 1 day')::date; reason text; chosen jsonb; candidates jsonb:='[]';
  ground jsonb; event jsonb; normal jsonb; disabled jsonb; entitlement numeric; lim numeric; documents jsonb;
BEGIN
  IF extract(year FROM month_day)<>2026 OR extract(day FROM month_day)<>1 OR wage<0 OR wage<>round(wage,2) THEN
    RAISE EXCEPTION 'Unsupported PSP year/month or invalid eligible wage' USING ERRCODE='23514'; END IF;
  IF facts IS NULL THEN reason:='NO_APPLICATION';
  ELSIF erp_psp_document_set(co,emp,jsonb_build_array((facts->>'application_document_id')::integer),'employee',end_day,'[["application"]]') IS NULL THEN reason:='APPLICATION_NOT_RECEIVED_IN_MONTH';
  ELSIF NOT (facts->>'employer_elected')::boolean THEN reason:='EMPLOYER_NOT_ELECTED';
  ELSIF (facts->>'prohibited_simultaneous_budget_income')::boolean THEN reason:='PROHIBITED_SIMULTANEOUS_BUDGET_INCOME';
  ELSE
    IF (facts->>'threshold_multiplier_elected')::boolean AND facts->>'other_parent_not_using_multiplier' IS DISTINCT FROM 'true' THEN
      RAISE EXCEPTION 'Child income-threshold election not proven' USING ERRCODE='23514'; END IF;
    FOR event IN SELECT value FROM jsonb_array_elements(facts->'events') LOOP
      IF event->>'kind' IN ('employment_termination','employee_death','residency_lost') AND date_trunc('month',(event->>'occurred_on')::date)<month_day THEN
        reason:='AFTER_LAST_ELIGIBLE_EMPLOYEE_MONTH'; EXIT; END IF;
      IF event->>'kind'='verified_169_2_4_violation' AND date_trunc('month',(event->>'occurred_on')::date)<=month_day THEN
        reason:='RIGHT_SUSPENDED_BY_169_2_4'; EXIT; END IF;
    END LOOP;
    IF reason IS NULL THEN
      FOR ground IN SELECT value FROM jsonb_array_elements(facts->'grounds') LOOP
        candidates:=candidates||jsonb_build_array(erp_psp_ground(co,emp,facts,ground,month_day,wage));
      END LOOP;
      SELECT value INTO normal FROM jsonb_array_elements(candidates) WHERE value->>'key'='children_two_plus';
      SELECT value INTO disabled FROM jsonb_array_elements(candidates) WHERE value->>'key'='disabled_child';
      IF jsonb_array_length(normal->'child_keys')>=2 AND jsonb_array_length(disabled->'child_keys')>0 THEN
        IF NOT (normal->'child_keys') @> (disabled->'child_keys') THEN RAISE EXCEPTION 'Disabled children outside combined child scope' USING ERRCODE='23514'; END IF;
        entitlement:=1664*(jsonb_array_length(normal->'child_keys')-jsonb_array_length(disabled->'child_keys'))+2496*jsonb_array_length(disabled->'child_keys');
        lim:=4660*CASE WHEN (facts->>'threshold_multiplier_elected')::boolean THEN jsonb_array_length(normal->'child_keys') ELSE 1 END;
        SELECT jsonb_agg(DISTINCT value ORDER BY value) INTO documents FROM jsonb_array_elements((normal->'document_ids')||(disabled->'document_ids'));
        candidates:=candidates||jsonb_build_array(erp_psp_candidate('children_combined',wage,entitlement,lim,'ELIGIBLE',normal->'child_keys',documents)
          ||jsonb_build_object('categories',jsonb_build_array('children_two_plus','disabled_child')));
      END IF;
      SELECT value INTO chosen FROM jsonb_array_elements(candidates) WHERE (value->>'applicable')::boolean
        ORDER BY (value->>'entitlement')::numeric DESC,(value->>'income_limit')::numeric DESC,value->>'key' COLLATE "C" LIMIT 1;
      reason:=CASE WHEN chosen IS NULL THEN 'NO_APPLICABLE_CANDIDATE' WHEN wage=0 THEN 'ZERO_ELIGIBLE_WAGE' ELSE 'ELIGIBLE' END;
    END IF;
  END IF;
  entitlement:=coalesce((chosen->>'entitlement')::numeric,0);
  RETURN jsonb_build_object('income_month',month_day,'status',CASE WHEN least(wage,entitlement)>0 THEN 'APPLIED' ELSE 'NOT_APPLIED' END,
    'reason',reason,'eligible_wage',wage,'lawful_entitlement',entitlement,'income_limit',(chosen->>'income_limit')::numeric,
    'applied',least(wage,entitlement),'selected_key',chosen->>'key','candidates',candidates,
    'normative_version','ua-pcu169-2026-retained-20261128-v1','normative_status','VERIFIED_CANDIDATE','income_source_ids',income_ids);
END $$;

CREATE FUNCTION erp_psp_numeric_entitlement(j jsonb) RETURNS jsonb LANGUAGE plpgsql IMMUTABLE AS $$
DECLARE key text; candidate jsonb; candidates jsonb:='[]';
BEGIN
  FOREACH key IN ARRAY ARRAY['eligible_wage','lawful_entitlement','income_limit','applied'] LOOP
    j:=jsonb_set(j,ARRAY[key],coalesce(to_jsonb((j->>key)::numeric),'null'::jsonb));
  END LOOP;
  FOR candidate IN SELECT value FROM jsonb_array_elements(j->'candidates') LOOP
    FOREACH key IN ARRAY ARRAY['entitlement','income_limit'] LOOP candidate:=jsonb_set(candidate,ARRAY[key],to_jsonb((candidate->>key)::numeric)); END LOOP;
    candidates:=candidates||jsonb_build_array(candidate);
  END LOOP;
  RETURN jsonb_set(j,ARRAY['candidates'],candidates);
END $$;

CREATE FUNCTION erp_psp_facts_check(c payroll_psp_claims) RETURNS void LANGUAGE plpgsql AS $$
DECLARE facts jsonb:=c.payload#>'{data,facts}'; item jsonb; doc payroll_psp_documents%ROWTYPE; application payroll_psp_documents%ROWTYPE;
BEGIN
  IF jsonb_typeof(facts->'employer_elected') IS DISTINCT FROM 'boolean'
    OR jsonb_typeof(facts->'threshold_multiplier_elected') IS DISTINCT FROM 'boolean'
    OR jsonb_typeof(facts->'prohibited_simultaneous_budget_income') IS DISTINCT FROM 'boolean'
    OR jsonb_typeof(facts->'other_parent_not_using_multiplier') NOT IN ('boolean','null')
    OR jsonb_array_length(facts->'grounds')<>(SELECT count(DISTINCT value->>'category') FROM jsonb_array_elements(facts->'grounds'))
    OR jsonb_array_length(facts->'children')<>(SELECT count(DISTINCT value->>'key') FROM jsonb_array_elements(facts->'children')) THEN
    RAISE EXCEPTION 'PSP factual booleans or distinct category/child membership required' USING ERRCODE='23514'; END IF;
  SELECT * INTO application FROM payroll_psp_documents WHERE company_id=c.company_id AND employee_id=c.employee_id AND id=(facts->>'application_document_id')::integer;
  IF application.id IS NULL OR application.document_kind<>'application' OR application.subject_key<>'employee'
    OR (c.event_kind IN ('application','change') AND application.received_on<>c.received_on) THEN
    RAISE EXCEPTION 'PSP application and actual receipt do not match' USING ERRCODE='23514'; END IF;
  FOR doc IN SELECT d.* FROM payroll_psp_documents d JOIN jsonb_array_elements(c.payload#>'{document_manifest,documents}') x ON d.id=(x->>'id')::integer AND d.company_id=c.company_id LOOP
    IF doc.received_on>c.received_on THEN RAISE EXCEPTION 'Claim cannot precede receipt of its documents' USING ERRCODE='23514'; END IF;
  END LOOP;
  FOR item IN SELECT value FROM jsonb_array_elements(facts->'grounds') LOOP
    IF NOT erp_psp_keys(item,ARRAY['category','status','document_ids','child_keys','began_on','not_in_registered_marriage'])
      OR item->>'category' IS NULL OR item->>'category' NOT IN ('base','children_two_plus','single_parent_child','disabled_child','chornobyl_1_2','student_no_budget_stipend','disability_i_ii','lifelong_human_rights_scholar','combat_abroad','highest_awards','wwii_or_disabled_combat_abroad','nazi_persecution_or_rehabilitated','forced_removal','leningrad_blockade')
      OR jsonb_typeof(item->'document_ids') IS DISTINCT FROM 'array' OR jsonb_typeof(item->'child_keys') IS DISTINCT FROM 'array'
      OR jsonb_typeof(item->'not_in_registered_marriage') NOT IN ('boolean','null') THEN
      RAISE EXCEPTION 'PSP ground must follow typed category/document facts' USING ERRCODE='23514'; END IF;
    PERFORM erp_psp_document_set(c.company_id,c.employee_id,item->'document_ids','employee',c.received_on,'[]');
  END LOOP;
  FOR item IN SELECT value FROM jsonb_array_elements(facts->'children') LOOP
    IF NOT erp_psp_keys(item,ARRAY['key','born_on','relationship','was_maintained_in_eligible_period','disabled_during_eligible_period','document_ids'])
      OR coalesce(length(trim(item->>'key')),0)=0 OR (item->>'born_on')::date IS NULL
      OR item->>'relationship' IS NULL OR item->>'relationship' NOT IN ('parent','guardian','trustee')
      OR jsonb_typeof(item->'was_maintained_in_eligible_period') IS DISTINCT FROM 'boolean'
      OR jsonb_typeof(item->'disabled_during_eligible_period') IS DISTINCT FROM 'boolean'
      OR jsonb_typeof(item->'document_ids') IS DISTINCT FROM 'array' OR jsonb_array_length(item->'document_ids')=0 THEN
      RAISE EXCEPTION 'PSP child requires complete typed facts and documents' USING ERRCODE='23514'; END IF;
    PERFORM erp_psp_document_set(c.company_id,c.employee_id,item->'document_ids',item->>'key',c.received_on,'[]');
  END LOOP;
  FOR item IN SELECT value FROM jsonb_array_elements(facts->'events') LOOP
    IF NOT erp_psp_keys(item,ARRAY['kind','occurred_on','subject_key','category','document_ids'])
      OR item->>'kind' IS NULL OR item->>'kind' NOT IN ('child_death','parent_rights_lost','child_state_maintenance','child_cadet_state_maintenance','status_lost','remarriage','child_disability_ended','employment_termination','employee_death','residency_lost','verified_169_2_4_violation')
      OR (item->>'occurred_on')::date IS NULL OR coalesce(length(trim(item->>'subject_key')),0)=0
      OR jsonb_typeof(item->'document_ids') IS DISTINCT FROM 'array' OR jsonb_array_length(item->'document_ids')=0
      OR EXISTS (SELECT 1 FROM payroll_psp_documents d WHERE d.company_id=c.company_id AND item->'document_ids' @> jsonb_build_array(d.id)
        AND d.issued_on<(item->>'occurred_on')::date) THEN
      RAISE EXCEPTION 'PSP lifecycle event requires actual dated documentary proof' USING ERRCODE='23514'; END IF;
    PERFORM erp_psp_document_set(c.company_id,c.employee_id,item->'document_ids',item->>'subject_key',c.received_on,'[]');
  END LOOP;
END $$;

CREATE FUNCTION erp_psp_review_insert() RETURNS trigger LANGUAGE plpgsql AS $$
DECLARE c payroll_psp_claims%ROWTYPE; previous payroll_psp_claims%ROWTYPE; manifest jsonb; ground jsonb;
BEGIN
  PERFORM id FROM companies WHERE id=NEW.company_id FOR UPDATE;
  SELECT * INTO c FROM payroll_psp_claims WHERE company_id=NEW.company_id AND id=NEW.claim_id;
  manifest:=erp_psp_claim_manifest(c);
  PERFORM erp_psp_facts_check(c);
  IF c.id IS NULL OR NEW.reviewed_by=c.created_by OR NEW.reviewed_fingerprint IS DISTINCT FROM c.fingerprint
    OR NEW.document_manifest IS DISTINCT FROM manifest OR NEW.document_manifest_sha256 IS DISTINCT FROM erp_psp_digest(manifest)
    OR NEW.normative_version<>'ua-pcu169-2026-retained-20261128-v1'
    OR NEW.normative_manifest_sha256<>'93eb422cd0eeb3fe3ed07d3f0040bfff73bf64fb5b2f8b6c6297a2f6dab3dd4c'
    OR extract(year FROM NEW.review_month)<>2026 THEN
    RAISE EXCEPTION 'PSP review must independently bind exact native facts and supported normative edition' USING ERRCODE='23514'; END IF;
  IF NEW.decision='approved' THEN
    IF c.event_kind IN ('withdrawal','restoration_evidence') THEN RAISE EXCEPTION 'Unimplemented PSP lifecycle branch' USING ERRCODE='23514'; END IF;
    SELECT p.* INTO previous FROM payroll_psp_claims p JOIN payroll_psp_claim_reviews r ON r.company_id=p.company_id AND r.claim_id=p.id AND r.decision='approved'
      WHERE p.company_id=c.company_id AND p.employee_id=c.employee_id ORDER BY p.revision DESC LIMIT 1;
    IF c.supersedes_id IS DISTINCT FROM previous.id OR (previous.id IS NOT NULL AND c.revision<=previous.revision) THEN
      RAISE EXCEPTION 'PSP approval must extend the exact latest approved facts' USING ERRCODE='23514'; END IF;
    IF previous.id IS NOT NULL THEN PERFORM erp_psp_event_extension(previous.payload->'data',c.payload->'data'); END IF;
    -- Validate every requested ground even when another global fact makes the
    -- complete claim ineligible; a reviewer cannot bless incomplete documents.
    FOR ground IN SELECT value FROM jsonb_array_elements(c.payload#>'{data,facts,grounds}') LOOP
      PERFORM erp_psp_ground(c.company_id,c.employee_id,c.payload#>'{data,facts}',ground,NEW.review_month,0);
    END LOOP;
    PERFORM erp_psp_entitlement(c.company_id,c.employee_id,c.payload#>'{data,facts}',NEW.review_month,0,'[]');
  END IF;
  RETURN NEW;
END $$;

CREATE FUNCTION erp_psp_event_effective(event jsonb) RETURNS date LANGUAGE sql IMMUTABLE AS $$
  SELECT CASE WHEN event->>'kind'='child_death' THEN make_date(extract(year FROM (event->>'occurred_on')::date)::integer+1,1,1)
    WHEN event->>'kind' IN ('employment_termination','employee_death','residency_lost')
      OR (event->>'kind'='status_lost' AND event->>'category' IN ('chornobyl_1_2','student_no_budget_stipend','disability_i_ii','lifelong_human_rights_scholar','combat_abroad','highest_awards','wwii_or_disabled_combat_abroad','nazi_persecution_or_rehabilitated','forced_removal','leningrad_blockade'))
      THEN (date_trunc('month',(event->>'occurred_on')::date)+interval '1 month')::date
    ELSE date_trunc('month',(event->>'occurred_on')::date)::date END
$$;

CREATE FUNCTION erp_psp_event_extension(previous_data jsonb, new_data jsonb) RETURNS void LANGUAGE plpgsql AS $$
DECLARE old_facts jsonb:=previous_data->'facts'; new_facts jsonb:=new_data->'facts'; collection text; item jsonb; prior jsonb; identity_key text;
BEGIN
  IF new_data->>'event_kind' NOT IN ('status_event','violation_notice') THEN RETURN; END IF;
  FOREACH collection IN ARRAY ARRAY['grounds','children'] LOOP
    identity_key:=CASE WHEN collection='grounds' THEN 'category' ELSE 'key' END;
    FOR item IN SELECT value FROM jsonb_array_elements(new_facts->collection) LOOP
      SELECT value INTO prior FROM jsonb_array_elements(old_facts->collection) WHERE value->>identity_key=item->>identity_key;
      IF prior IS NULL OR NOT (item->'document_ids') @> (prior->'document_ids') THEN
        RAISE EXCEPTION 'PSP event-only snapshot removed prior documentary evidence' USING ERRCODE='23514'; END IF;
    END LOOP;
    old_facts:=jsonb_set(old_facts,ARRAY[collection],(SELECT coalesce(jsonb_agg(value-'document_ids' ORDER BY value->>identity_key),'[]') FROM jsonb_array_elements(old_facts->collection)));
    new_facts:=jsonb_set(new_facts,ARRAY[collection],(SELECT coalesce(jsonb_agg(value-'document_ids' ORDER BY value->>identity_key),'[]') FROM jsonb_array_elements(new_facts->collection)));
  END LOOP;
  IF (old_facts-'events') IS DISTINCT FROM (new_facts-'events') OR NOT (new_facts->'events') @> (old_facts->'events') THEN
    RAISE EXCEPTION 'PSP event-only snapshot changed entitlement facts or removed past events' USING ERRCODE='23514'; END IF;
END $$;

CREATE FUNCTION erp_psp_review_snapshot(r payroll_psp_claim_reviews) RETURNS jsonb LANGUAGE sql STABLE STRICT AS $$
  SELECT to_jsonb(r)||jsonb_build_object('reviewed_at',
    to_char(r.reviewed_at AT TIME ZONE 'UTC','YYYY-MM-DD"T"HH24:MI:SS')
    ||CASE WHEN extract(microseconds FROM r.reviewed_at)::bigint % 1000000=0 THEN ''
      ELSE '.'||to_char(r.reviewed_at AT TIME ZONE 'UTC','US') END||'+00:00')
$$;

CREATE FUNCTION erp_psp_claim_context(co integer, emp integer, month_day date) RETURNS jsonb LANGUAGE plpgsql AS $$
DECLARE c payroll_psp_claims%ROWTYPE; r payroll_psp_claim_reviews%ROWTYPE; previous payroll_psp_claims%ROWTYPE;
  app_doc payroll_psp_documents%ROWTYPE; manifest jsonb; reference jsonb; lineage jsonb:='[]'; events jsonb:='{}';
  doc_events jsonb:='{}'; child_identities jsonb:='{}'; contributing integer[]:='{}'; base_id integer; anchor_id integer;
  event jsonb; item jsonb; key text; doc_key text; doc_id text; child_key text; end_day date:=(month_day+interval '1 month - 1 day')::date;
BEGIN
  IF extract(day FROM month_day)<>1 THEN RAISE EXCEPTION 'PSP context month must begin on day one' USING ERRCODE='23514'; END IF;
  FOR c IN SELECT p.* FROM payroll_psp_claims p JOIN payroll_psp_claim_reviews v ON v.company_id=p.company_id AND v.claim_id=p.id AND v.decision='approved'
    WHERE p.company_id=co AND p.employee_id=emp ORDER BY p.revision LOOP
    SELECT * INTO r FROM payroll_psp_claim_reviews WHERE company_id=co AND claim_id=c.id;
    manifest:=erp_psp_claim_manifest(c); PERFORM erp_psp_facts_check(c);
    SELECT * INTO app_doc FROM payroll_psp_documents WHERE company_id=co AND id=(c.payload#>>'{data,facts,application_document_id}')::integer;
    IF c.supersedes_id IS DISTINCT FROM previous.id OR (previous.id IS NOT NULL AND (c.revision<=previous.revision OR c.received_on<previous.received_on))
      OR r.reviewed_by=c.created_by OR r.reviewed_fingerprint<>c.fingerprint OR r.document_manifest<>manifest
      OR r.document_manifest_sha256<>erp_psp_digest(manifest) OR r.normative_version<>'ua-pcu169-2026-retained-20261128-v1'
      OR r.normative_manifest_sha256<>'93eb422cd0eeb3fe3ed07d3f0040bfff73bf64fb5b2f8b6c6297a2f6dab3dd4c' THEN
      RAISE EXCEPTION 'PSP approved source lineage, review or document evidence invalid' USING ERRCODE='23514'; END IF;
    IF previous.id IS NOT NULL THEN PERFORM erp_psp_event_extension(previous.payload->'data',c.payload->'data'); END IF;
    FOR item IN SELECT value FROM jsonb_array_elements(c.payload#>'{data,facts,children}') LOOP
      child_key:=item->>'key';
      IF child_identities ? child_key AND child_identities->>child_key IS DISTINCT FROM item->>'born_on' THEN
        RAISE EXCEPTION 'PSP child identity changed across claims' USING ERRCODE='23514'; END IF;
      child_identities:=child_identities||jsonb_build_object(child_key,item->>'born_on');
    END LOOP;
    reference:=jsonb_build_object('claim_id',c.id,'revision',c.revision,'supersedes_id',c.supersedes_id,'received_on',c.received_on,
      'application_received_on',app_doc.received_on,'claim_fingerprint',c.fingerprint,'review_id',r.id,'reviewed_fingerprint',r.reviewed_fingerprint,
      'review_sha256',erp_psp_digest(erp_psp_review_snapshot(r)),'document_manifest_sha256',r.document_manifest_sha256,'normative_manifest_sha256',r.normative_manifest_sha256);
    lineage:=lineage||jsonb_build_array(reference);
    IF app_doc.received_on<=end_day AND c.event_kind IN ('application','change','status_event','violation_notice') THEN base_id:=c.id; END IF;
    IF c.event_kind IN ('withdrawal','restoration_evidence') AND c.received_on<=end_day THEN
      RAISE EXCEPTION 'Unimplemented PSP lifecycle action' USING ERRCODE='23514'; END IF;
    FOR event IN SELECT value FROM jsonb_array_elements(c.payload#>'{data,facts,events}') WHERE (value->>'occurred_on')::date<=end_day LOOP
      key:=erp_psp_digest(jsonb_build_object('kind',event->'kind','occurred_on',event->'occurred_on','subject_key',event->'subject_key','category',event->'category'));
      FOR doc_id IN SELECT value FROM jsonb_array_elements_text(event->'document_ids') LOOP
        doc_key:=erp_psp_digest(jsonb_build_array(doc_id::integer,event->>'kind',event->>'subject_key'));
        IF doc_events ? doc_key AND doc_events->>doc_key<>key THEN RAISE EXCEPTION 'Conflicting PSP lifecycle event using same document' USING ERRCODE='23514'; END IF;
        doc_events:=doc_events||jsonb_build_object(doc_key,key);
      END LOOP;
      IF NOT events ? key THEN
        events:=events||jsonb_build_object(key,event||jsonb_build_object('source_claim_id',c.id,'source_review_id',r.id,'source_claim_fingerprint',c.fingerprint,
          'document_manifest_sha256',r.document_manifest_sha256,'event_sha256',key));
        contributing:=array_append(contributing,c.id);
      END IF;
    END LOOP;
    previous:=c; anchor_id:=c.id;
  END LOOP;
  FOR c IN SELECT p.* FROM payroll_psp_claims p WHERE p.company_id=co AND p.employee_id=emp
    AND NOT EXISTS (SELECT 1 FROM payroll_psp_claim_reviews r1 WHERE r1.company_id=p.company_id AND r1.claim_id=p.id) LOOP
    -- Native source loader validates every unrejected source before deciding
    -- whether the current pending successor affects this income month.
    PERFORM erp_psp_claim_manifest(c); PERFORM erp_psp_facts_check(c);
    IF c.supersedes_id IS DISTINCT FROM anchor_id THEN CONTINUE; END IF;
    SELECT * INTO app_doc FROM payroll_psp_documents WHERE company_id=co AND id=(c.payload#>>'{data,facts,application_document_id}')::integer;
    IF (c.event_kind IN ('application','change') AND app_doc.received_on<=end_day)
      OR (c.event_kind IN ('status_event','violation_notice','withdrawal','restoration_evidence') AND c.received_on<=end_day)
      OR EXISTS (SELECT 1 FROM jsonb_array_elements(c.payload#>'{data,facts,events}') e WHERE erp_psp_event_effective(e)<=month_day
        AND NOT events ? erp_psp_digest(jsonb_build_object('kind',e->'kind','occurred_on',e->'occurred_on','subject_key',e->'subject_key','category',e->'category'))) THEN
      RAISE EXCEPTION 'Pending PSP facts require independent review for this income month' USING ERRCODE='23514'; END IF;
  END LOOP;
  IF base_id IS NOT NULL THEN contributing:=array_append(contributing,base_id); END IF;
  RETURN jsonb_build_object('schema','psp-approved-claim-context-v1','company_id',co,'employee_id',emp,'income_month',month_day,
    'anchor_id',anchor_id,'entitlement_claim_id',base_id,'approved_lineage',lineage,
    'contributing_claims',(SELECT coalesce(jsonb_agg(value ORDER BY ord),'[]') FROM jsonb_array_elements(lineage) WITH ORDINALITY t(value,ord) WHERE (value->>'claim_id')::integer=ANY(contributing)),
    'lifecycle_events',(SELECT coalesce(jsonb_agg(kv.value ORDER BY kv.key COLLATE "C"),'[]') FROM jsonb_each(events) kv));
END $$;

CREATE FUNCTION erp_psp_context_facts(context jsonb) RETURNS jsonb LANGUAGE plpgsql AS $$
DECLARE facts jsonb;
BEGIN
  IF context->>'entitlement_claim_id' IS NULL THEN RETURN NULL; END IF;
  SELECT payload#>'{data,facts}' INTO facts FROM payroll_psp_claims WHERE company_id=(context->>'company_id')::integer AND id=(context->>'entitlement_claim_id')::integer;
  RETURN jsonb_set(facts,ARRAY['events'],(SELECT coalesce(jsonb_agg(value-ARRAY['source_claim_id','source_review_id','source_claim_fingerprint','document_manifest_sha256','event_sha256'] ORDER BY ord),'[]')
    FROM jsonb_array_elements(context->'lifecycle_events') WITH ORDINALITY t(value,ord)));
END $$;

CREATE FUNCTION erp_psp_month_source(d payroll_psp_monthly_decisions, require_current boolean) RETURNS void LANGUAGE plpgsql AS $$
DECLARE s jsonb:=d.source_snapshot; p payroll_periods%ROWTYPE; c payroll_calculations%ROWTYPE; l payroll_calculation_lines%ROWTYPE;
  item jsonb; income jsonb; scope_id integer; actual_ids jsonb; expected_ids jsonb; expected_kind text;
BEGIN
  IF s->>'schema' IS DISTINCT FROM 'payroll-psp-month-source-v1'
    OR (s->>'company_id')::integer IS DISTINCT FROM d.company_id OR (s->>'employee_id')::integer IS DISTINCT FROM d.employee_id
    OR (s->>'payroll_period_id')::integer IS DISTINCT FROM d.payroll_period_id OR (s->>'income_month')::date IS DISTINCT FROM d.income_month
    OR erp_psp_digest(s) IS DISTINCT FROM d.source_scope_sha256 THEN
    RAISE EXCEPTION 'PSP month source identity or fingerprint mismatch' USING ERRCODE='23514'; END IF;
  SELECT * INTO p FROM payroll_periods WHERE company_id=d.company_id AND id=d.payroll_period_id;
  IF p.id IS NULL OR p.start_date<>d.income_month OR p.end_date<>(d.income_month+interval '1 month - 1 day')::date
    OR to_jsonb(p) IS DISTINCT FROM to_jsonb(jsonb_populate_record(NULL::payroll_periods,s->'period'))
    OR jsonb_typeof(s->'contracts') IS DISTINCT FROM 'array' OR jsonb_typeof(s->'calculations') IS DISTINCT FROM 'array'
    OR jsonb_typeof(s->'calculation_ids') IS DISTINCT FROM 'array' OR jsonb_typeof(s->'incomes') IS DISTINCT FROM 'array'
    OR jsonb_array_length(s->'calculation_ids')=0 THEN
    RAISE EXCEPTION 'PSP source requires exact full calendar month and native members' USING ERRCODE='23514'; END IF;
  SELECT coalesce(jsonb_agg(ec.id ORDER BY ec.id),'[]') INTO actual_ids FROM employment_contracts ec
    WHERE ec.company_id=d.company_id AND ec.employee_id=d.employee_id AND ec.status<>'cancelled'
      AND ec.start_date<=p.end_date AND (ec.end_date IS NULL OR ec.end_date>=p.start_date);
  SELECT coalesce(jsonb_agg((value->>'id')::integer ORDER BY (value->>'id')::integer),'[]') INTO expected_ids FROM jsonb_array_elements(s->'contracts');
  IF actual_ids IS DISTINCT FROM expected_ids OR EXISTS (SELECT 1 FROM jsonb_array_elements(s->'contracts') x WHERE NOT EXISTS (
    SELECT 1 FROM employment_contracts ec WHERE ec.company_id=d.company_id AND ec.employee_id=d.employee_id AND ec.id=(x->>'id')::integer
      AND to_jsonb(ec)=to_jsonb(jsonb_populate_record(NULL::employment_contracts,x)))) THEN
    RAISE EXCEPTION 'PSP applicable contract membership or native facts changed' USING ERRCODE='23514'; END IF;
  IF s->'calculation_ids' IS DISTINCT FROM (SELECT jsonb_agg(DISTINCT value::integer ORDER BY value::integer) FROM jsonb_array_elements_text(s->'calculation_ids'))
    OR s->'calculation_ids' IS DISTINCT FROM (SELECT jsonb_agg((value->>'id')::integer ORDER BY (value->>'id')::integer) FROM jsonb_array_elements(s->'calculations')) THEN
    RAISE EXCEPTION 'PSP calculation source membership is incomplete or duplicated' USING ERRCODE='23514'; END IF;
  IF require_current THEN
    SELECT jsonb_agg(pc.id ORDER BY pc.id) INTO actual_ids FROM payroll_calculations pc JOIN employment_contracts ec
      ON ec.company_id=pc.company_id AND ec.id=pc.employment_contract_id WHERE pc.company_id=d.company_id
      AND pc.payroll_period_id=p.id AND ec.employee_id=d.employee_id AND ec.status<>'cancelled'
      AND ec.start_date<=p.end_date AND (ec.end_date IS NULL OR ec.end_date>=p.start_date)
      AND (pc.revision=1 OR EXISTS (SELECT 1 FROM payroll_corrections x WHERE x.company_id=pc.company_id AND x.replacement_payroll_calculation_id=pc.id))
      AND NOT EXISTS (SELECT 1 FROM payroll_corrections x WHERE x.company_id=pc.company_id AND x.original_payroll_calculation_id=pc.id);
    IF actual_ids IS DISTINCT FROM s->'calculation_ids' OR jsonb_array_length(actual_ids)<>jsonb_array_length(s->'contracts') THEN
      RAISE EXCEPTION 'PSP decision must include every current employee-month calculation exactly once' USING ERRCODE='23514'; END IF;
  END IF;
  FOR item IN SELECT value FROM jsonb_array_elements(s->'calculations') LOOP
    SELECT * INTO c FROM payroll_calculations WHERE company_id=d.company_id AND id=(item->>'id')::integer;
    SELECT b.scope_id INTO scope_id FROM payroll_calculation_tax_policy_bindings b WHERE b.company_id=d.company_id AND b.calculation_id=c.id;
    IF c.id IS NULL OR c.currency_code<>'UAH' OR c.payroll_period_id<>p.id
      OR NOT EXISTS (SELECT 1 FROM employment_contracts ec WHERE ec.company_id=c.company_id AND ec.id=c.employment_contract_id AND ec.employee_id=d.employee_id)
      OR (to_jsonb(c)-'history_creation_xid') IS DISTINCT FROM (to_jsonb(jsonb_populate_record(NULL::payroll_calculations,item))-'history_creation_xid')
      OR (item->>'tax_policy_scope_id')::integer IS DISTINCT FROM scope_id
      OR c.gross_amount IS DISTINCT FROM (SELECT coalesce(sum(amount),0) FROM payroll_calculation_lines WHERE company_id=c.company_id AND payroll_calculation_id=c.id)
      OR jsonb_typeof(item->'earning_lines') IS DISTINCT FROM 'array'
      OR jsonb_array_length(item->'earning_lines')<>(SELECT count(*) FROM payroll_calculation_lines WHERE company_id=c.company_id AND payroll_calculation_id=c.id)
      OR jsonb_array_length(item->'earning_lines')<>(SELECT count(DISTINCT value->>'id') FROM jsonb_array_elements(item->'earning_lines'))
      OR EXISTS (SELECT 1 FROM jsonb_array_elements(item->'earning_lines') e WHERE NOT EXISTS (
        SELECT 1 FROM payroll_calculation_lines n WHERE n.company_id=c.company_id AND n.payroll_calculation_id=c.id
          AND to_jsonb(n)=to_jsonb(jsonb_populate_record(NULL::payroll_calculation_lines,e)))) THEN
      RAISE EXCEPTION 'PSP calculation, tax scope or frozen earning source changed' USING ERRCODE='23514'; END IF;
  END LOOP;
  SELECT coalesce(jsonb_agg(l1.id ORDER BY l1.id),'[]') INTO actual_ids FROM payroll_calculation_lines l1
    WHERE l1.company_id=d.company_id AND s->'calculation_ids' @> jsonb_build_array(l1.payroll_calculation_id);
  SELECT coalesce(jsonb_agg((value->>'payroll_calculation_line_id')::integer ORDER BY (value->>'payroll_calculation_line_id')::integer),'[]')
    INTO expected_ids FROM jsonb_array_elements(s->'incomes');
  IF actual_ids IS DISTINCT FROM expected_ids THEN RAISE EXCEPTION 'PSP income source must classify every native earning exactly once' USING ERRCODE='23514'; END IF;
  FOR income IN SELECT value FROM jsonb_array_elements(s->'incomes') LOOP
    SELECT * INTO l FROM payroll_calculation_lines WHERE company_id=d.company_id AND id=(income->>'payroll_calculation_line_id')::integer;
    SELECT * INTO c FROM payroll_calculations WHERE company_id=d.company_id AND id=l.payroll_calculation_id;
    expected_kind:=CASE l.line_type WHEN 'salary' THEN 'salary' WHEN 'supplement' THEN 'salary' WHEN 'minimum_wage' THEN 'salary'
      WHEN 'leave_compensation' THEN 'salary' WHEN 'vacation_pay' THEN 'leave' WHEN 'sick_pay' THEN 'sick' WHEN 'severance' THEN 'severance' END;
    IF expected_kind IS NULL THEN RAISE EXCEPTION 'PSP manual or unclassified earnings require native reviewed attribution' USING ERRCODE='23514'; END IF;
    IF (income->>'calculation_id')::integer IS DISTINCT FROM c.id OR (income->>'income_month')::date IS DISTINCT FROM d.income_month
      OR (income->>'amount')::numeric IS DISTINCT FROM l.amount OR income->>'classification' IS DISTINCT FROM expected_kind
      OR (income->>'source_effective_from')::date IS DISTINCT FROM l.source_effective_from
      OR (income->>'source_effective_to')::date IS DISTINCT FROM l.source_effective_to
      OR (l.source_effective_from IS NOT NULL AND l.source_effective_from NOT BETWEEN p.start_date AND p.end_date)
      OR (l.source_effective_to IS NOT NULL AND l.source_effective_to NOT BETWEEN p.start_date AND p.end_date)
      OR income#>>'{source_proof,schema}' IS DISTINCT FROM 'payroll-psp-income-source-v1'
      OR (income#>>'{source_proof,calculation_id}')::integer IS DISTINCT FROM c.id
      OR income#>>'{source_proof,correction_basis_sha256}' IS DISTINCT FROM erp_psp_digest(coalesce(c.minimum_wage_assessment::jsonb,'null'::jsonb))
      OR to_jsonb(l) IS DISTINCT FROM to_jsonb(jsonb_populate_record(NULL::payroll_calculation_lines,income#>'{source_proof,earning_line}')) THEN
      RAISE EXCEPTION 'PSP income amount, classification, month or exact native proof mismatch' USING ERRCODE='23514'; END IF;
  END LOOP;
END $$;

CREATE FUNCTION erp_psp_legacy_check(d payroll_psp_monthly_decisions, wage numeric, income_ids jsonb) RETURNS void LANGUAGE plpgsql AS $$
DECLARE s jsonb:=d.source_snapshot->'legacy'; part jsonb; params jsonb; entry jsonb; a jsonb; e jsonb:=d.decision->'entitlement';
  current_calc payroll_calculations%ROWTYPE; cursor_calc payroll_calculations%ROWTYPE; prior_calc payroll_calculations%ROWTYPE;
  header payroll_statutory_results%ROWTYPE; profile payroll_employee_tax_profiles%ROWTYPE; rule payroll_statutory_base_rules%ROWTYPE;
  path jsonb; original_applied numeric; total_original numeric:=0; actual_ids jsonb; declared_ids jsonb; used_headers integer[]:='{}';
  signature jsonb; signatures jsonb:='[]'; new_signature jsonb; nominal numeric; lim numeric; applied numeric;
BEGIN
  IF jsonb_typeof(s) IS DISTINCT FROM 'object' OR jsonb_typeof(s->'calculations') IS DISTINCT FROM 'array'
    OR d.source_snapshot->'calculation_ids' IS DISTINCT FROM (SELECT jsonb_agg((value->>'calculation_id')::integer ORDER BY (value->>'calculation_id')::integer) FROM jsonb_array_elements(s->'calculations')) THEN
    RAISE EXCEPTION 'Legacy PSP requires complete native monthly ancestry' USING ERRCODE='23514'; END IF;
  FOR part IN SELECT value FROM jsonb_array_elements(s->'calculations') LOOP
    SELECT * INTO current_calc FROM payroll_calculations WHERE company_id=d.company_id AND id=(part->>'calculation_id')::integer;
    cursor_calc:=current_calc; path:='[]';
    LOOP
      IF cursor_calc.id IS NULL OR path @> jsonb_build_array(cursor_calc.id) THEN RAISE EXCEPTION 'Invalid legacy payroll correction ancestry' USING ERRCODE='23514'; END IF;
      path:=path||jsonb_build_array(cursor_calc.id);
      SELECT * INTO header FROM payroll_statutory_results WHERE company_id=d.company_id AND payroll_calculation_id=cursor_calc.id AND psp_legacy_accepted;
      EXIT WHEN header.id IS NOT NULL;
      SELECT p.* INTO prior_calc FROM payroll_corrections pc JOIN payroll_calculations p ON p.company_id=pc.company_id AND p.id=pc.original_payroll_calculation_id
        WHERE pc.company_id=d.company_id AND pc.replacement_payroll_calculation_id=cursor_calc.id;
      IF prior_calc.id IS NULL OR prior_calc.employment_contract_id<>current_calc.employment_contract_id OR prior_calc.payroll_period_id<>d.payroll_period_id
        OR prior_calc.revision<>cursor_calc.revision-1 THEN RAISE EXCEPTION 'Legacy PSP has no exact pre-cutover native anchor' USING ERRCODE='23514'; END IF;
      cursor_calc:=prior_calc;
    END LOOP;
    IF cursor_calc.id=(part->>'calculation_id')::integer OR header.id=ANY(used_headers)
      OR (part->>'anchor_calculation_id')::integer IS DISTINCT FROM cursor_calc.id OR (part->>'statutory_result_id')::integer IS DISTINCT FROM header.id
      OR part->'lineage_ids' IS DISTINCT FROM path THEN RAISE EXCEPTION 'Legacy PSP anchor identity or complete correction path mismatch' USING ERRCODE='23514'; END IF;
    IF EXISTS (SELECT 1 FROM payroll_statutory_result_lines WHERE company_id=d.company_id AND payroll_statutory_result_id=header.id AND source_psp_decision_id IS NOT NULL) THEN
      RAISE EXCEPTION 'Pre-cutover PSP witness cannot contain later native PSP provenance' USING ERRCODE='23514'; END IF;
    used_headers:=array_append(used_headers,header.id);
    SELECT coalesce(sum(benefit_amount_applied),0) INTO original_applied FROM payroll_statutory_result_lines WHERE company_id=d.company_id AND payroll_statutory_result_id=header.id AND component='personal_income_tax';
    IF (part->>'original_applied')::numeric IS DISTINCT FROM original_applied THEN RAISE EXCEPTION 'Legacy applied amount differs from accepted statutory history' USING ERRCODE='23514'; END IF;
    total_original:=total_original+original_applied; params:=part->'native_parameters';
    IF part->>'native_parameters_sha256' IS DISTINCT FROM erp_psp_digest(params) OR NOT erp_psp_keys(params,ARRAY['profiles','rules','evidence'])
      OR jsonb_typeof(params->'profiles') IS DISTINCT FROM 'array' OR jsonb_typeof(params->'rules') IS DISTINCT FROM 'array' OR jsonb_typeof(params->'evidence') IS DISTINCT FROM 'array' THEN
      RAISE EXCEPTION 'Legacy nominal parameters require exact native documentary snapshots' USING ERRCODE='23514'; END IF;
    SELECT coalesce(jsonb_agg(id ORDER BY id),'[]') INTO actual_ids FROM payroll_employee_tax_profiles p WHERE p.company_id=d.company_id AND p.category='benefit_eligible'
      AND EXISTS (SELECT 1 FROM payroll_statutory_result_lines l WHERE l.company_id=d.company_id AND l.payroll_statutory_result_id=header.id AND l.component='personal_income_tax' AND l.source_tax_profile_id=p.id);
    SELECT coalesce(jsonb_agg((value->>'id')::integer ORDER BY (value->>'id')::integer),'[]') INTO declared_ids FROM jsonb_array_elements(params->'profiles');
    IF actual_ids IS DISTINCT FROM declared_ids OR EXISTS (SELECT 1 FROM jsonb_array_elements(params->'profiles') j WHERE NOT EXISTS (
      SELECT 1 FROM payroll_employee_tax_profiles p WHERE p.company_id=d.company_id AND p.employee_id=d.employee_id AND p.id=(j->>'id')::integer
        AND to_jsonb(p)=to_jsonb(jsonb_populate_record(NULL::payroll_employee_tax_profiles,j)))) THEN
      RAISE EXCEPTION 'Legacy tax profile parameters changed or omitted' USING ERRCODE='23514'; END IF;
    SELECT coalesce(jsonb_agg(id ORDER BY id),'[]') INTO actual_ids FROM payroll_statutory_base_rules r WHERE r.company_id=d.company_id AND r.base_mode='gross_after_benefit'
      AND EXISTS (SELECT 1 FROM payroll_statutory_result_lines l WHERE l.company_id=d.company_id AND l.payroll_statutory_result_id=header.id AND l.component='personal_income_tax' AND l.source_base_rule_id=r.id);
    SELECT coalesce(jsonb_agg((value->>'id')::integer ORDER BY (value->>'id')::integer),'[]') INTO declared_ids FROM jsonb_array_elements(params->'rules');
    IF actual_ids IS DISTINCT FROM declared_ids OR EXISTS (SELECT 1 FROM jsonb_array_elements(params->'rules') j WHERE NOT EXISTS (
      SELECT 1 FROM payroll_statutory_base_rules r WHERE r.company_id=d.company_id AND r.id=(j->>'id')::integer
        AND to_jsonb(r)=to_jsonb(jsonb_populate_record(NULL::payroll_statutory_base_rules,j)))) THEN
      RAISE EXCEPTION 'Legacy tax base parameters changed or omitted' USING ERRCODE='23514'; END IF;
    SELECT coalesce(jsonb_agg(id ORDER BY id),'[]') INTO actual_ids FROM payroll_employee_tax_evidence te WHERE te.company_id=d.company_id AND te.employee_id=d.employee_id
      AND EXISTS (SELECT 1 FROM jsonb_array_elements(params->'profiles') j WHERE (j->>'tax_evidence_id')::integer=te.id);
    SELECT coalesce(jsonb_agg((value->>'id')::integer ORDER BY (value->>'id')::integer),'[]') INTO declared_ids FROM jsonb_array_elements(params->'evidence');
    IF actual_ids IS DISTINCT FROM declared_ids OR EXISTS (SELECT 1 FROM jsonb_array_elements(params->'evidence') j WHERE NOT EXISTS (
      SELECT 1 FROM payroll_employee_tax_evidence te WHERE te.company_id=d.company_id AND te.employee_id=d.employee_id AND te.id=(j->>'id')::integer
        AND to_jsonb(te)=to_jsonb(jsonb_populate_record(NULL::payroll_employee_tax_evidence,j)))) THEN
      RAISE EXCEPTION 'Legacy independently retained tax evidence changed or omitted' USING ERRCODE='23514'; END IF;
    -- The bounded compatibility path keeps the exact native per-calculation
    -- profile/rule/evidence snapshots, not merely an equal arbitrary amount.
    SELECT coalesce(jsonb_agg(id ORDER BY id),'[]') INTO actual_ids FROM payroll_employee_tax_profiles p WHERE p.company_id=d.company_id AND p.category='benefit_eligible'
      AND EXISTS (SELECT 1 FROM jsonb_array_elements(d.decision->'allocations') a WHERE (a->>'calculation_id')::integer=current_calc.id AND (a->>'source_tax_profile_id')::integer=p.id);
    SELECT coalesce(jsonb_agg((value->>'id')::integer ORDER BY (value->>'id')::integer),'[]') INTO declared_ids FROM jsonb_array_elements(params->'profiles');
    IF actual_ids IS DISTINCT FROM declared_ids THEN RAISE EXCEPTION 'Legacy replay changed exact native PSP profile membership' USING ERRCODE='23514'; END IF;
    SELECT coalesce(jsonb_agg(id ORDER BY id),'[]') INTO actual_ids FROM payroll_statutory_base_rules r WHERE r.company_id=d.company_id AND r.base_mode='gross_after_benefit'
      AND EXISTS (SELECT 1 FROM jsonb_array_elements(d.decision->'allocations') a WHERE (a->>'calculation_id')::integer=current_calc.id AND (a->>'source_base_rule_id')::integer=r.id);
    SELECT coalesce(jsonb_agg((value->>'id')::integer ORDER BY (value->>'id')::integer),'[]') INTO declared_ids FROM jsonb_array_elements(params->'rules');
    IF actual_ids IS DISTINCT FROM declared_ids THEN RAISE EXCEPTION 'Legacy replay changed exact native PSP rule membership' USING ERRCODE='23514'; END IF;
    FOR signature IN SELECT DISTINCT jsonb_build_object('benefit_code',p.benefit_code,'tax_evidence_id',p.tax_evidence_id,
      'nominal',coalesce(p.benefit_amount_override,r.benefit_amount),'limit',coalesce(p.benefit_income_limit_override,r.benefit_income_limit))
      FROM payroll_statutory_result_lines l JOIN payroll_employee_tax_profiles p ON p.company_id=l.company_id AND p.id=l.source_tax_profile_id
      JOIN payroll_statutory_base_rules r ON r.company_id=l.company_id AND r.id=l.source_base_rule_id
      WHERE l.company_id=d.company_id AND l.payroll_statutory_result_id=header.id AND l.component='personal_income_tax'
        AND p.category='benefit_eligible' AND r.base_mode='gross_after_benefit' LOOP
      IF NOT signatures @> jsonb_build_array(signature) THEN signatures:=signatures||jsonb_build_array(signature); END IF;
    END LOOP;
  END LOOP;
  IF total_original<=0 OR (s->>'original_month_applied')::numeric IS DISTINCT FROM total_original OR jsonb_array_length(signatures)=0 THEN
    RAISE EXCEPTION 'Legacy replay requires actually applied pre-cutover monthly PSP' USING ERRCODE='23514'; END IF;
  IF (SELECT count(DISTINCT value->'nominal') FROM jsonb_array_elements(signatures))<>1
    OR (SELECT count(DISTINCT value->'limit') FROM jsonb_array_elements(signatures))<>1 THEN
    RAISE EXCEPTION 'Legacy monthly PSP parameters must be unambiguous' USING ERRCODE='23514'; END IF;
  nominal:=(signatures#>>'{0,nominal}')::numeric; lim:=(signatures#>>'{0,limit}')::numeric;
  IF nominal IS NULL OR nominal<0 OR lim IS NULL OR lim<=0 THEN RAISE EXCEPTION 'Legacy nominal entitlement or threshold missing' USING ERRCODE='23514'; END IF;
  FOR a IN SELECT value FROM jsonb_array_elements(d.decision->'allocations') LOOP
    SELECT * INTO profile FROM payroll_employee_tax_profiles WHERE company_id=d.company_id AND id=(a->>'source_tax_profile_id')::integer;
    SELECT * INTO rule FROM payroll_statutory_base_rules WHERE company_id=d.company_id AND id=(a->>'source_base_rule_id')::integer;
    IF profile.category='benefit_eligible' AND rule.base_mode='gross_after_benefit' THEN
      new_signature:=jsonb_build_object('benefit_code',profile.benefit_code,'tax_evidence_id',profile.tax_evidence_id,
        'nominal',coalesce(profile.benefit_amount_override,rule.benefit_amount),'limit',coalesce(profile.benefit_income_limit_override,rule.benefit_income_limit));
      IF NOT signatures @> jsonb_build_array(new_signature) THEN RAISE EXCEPTION 'Changed native entitlement parameters require authoritative PSP claim' USING ERRCODE='23514'; END IF;
    ELSIF (a->>'benefit_amount_applied')::numeric>0 THEN RAISE EXCEPTION 'Legacy PSP allocation lacks original matching beneficiary parameters' USING ERRCODE='23514'; END IF;
  END LOOP;
  applied:=(e->>'applied')::numeric;
  IF applied IS NULL OR applied<0 OR applied>total_original OR applied>least(nominal,wage)
    OR (lim IS NOT NULL AND wage>lim AND applied<>0)
    OR (e->>'eligible_wage')::numeric IS DISTINCT FROM wage OR (e->>'frozen_entitlement_amount')::numeric IS DISTINCT FROM nominal
    OR (e->>'income_limit')::numeric IS DISTINCT FROM lim OR e->'lawful_entitlement' IS DISTINCT FROM 'null'::jsonb
    OR e->>'income_month' IS DISTINCT FROM d.income_month::text OR e->>'status' IS DISTINCT FROM 'LEGACY_FROZEN_REPLAY'
    OR e->>'reason' IS DISTINCT FROM 'UNCHANGED_PRE_CUTOVER_ENTITLEMENT' OR e->'selected_key' IS DISTINCT FROM 'null'::jsonb
    OR e->'candidates' IS DISTINCT FROM '[]'::jsonb OR e->'income_source_ids' IS DISTINCT FROM income_ids
    OR e->>'normative_version' IS DISTINCT FROM d.normative_version OR e->>'normative_status' IS DISTINCT FROM 'LEGACY_NOT_NORMATIVELY_APPROVED' THEN
    RAISE EXCEPTION 'Legacy PSP replay exceeds or misstates its frozen historical entitlement' USING ERRCODE='23514'; END IF;
END $$;

CREATE FUNCTION erp_psp_allocations_check(d payroll_psp_monthly_decisions) RETURNS void LANGUAGE plpgsql AS $$
DECLARE allocation jsonb; source jsonb; l payroll_calculation_lines%ROWTYPE; rate payroll_statutory_rates%ROWTYPE;
  profile payroll_employee_tax_profiles%ROWTYPE; rule payroll_statutory_base_rules%ROWTYPE;
  gross numeric; before_psp numeric; after_psp numeric; benefit numeric; total_benefit numeric:=0; severance boolean; expected_before numeric;
BEGIN
  IF jsonb_typeof(d.decision->'allocations') IS DISTINCT FROM 'array' THEN
    RAISE EXCEPTION 'PSP decision requires full native PIT allocations' USING ERRCODE='23514'; END IF;
  -- Empty earnings after a genuine full recall have no PIT source to invent.
  -- Every member with even a zero-valued native earning must still be covered.
  IF (SELECT coalesce(jsonb_agg(DISTINCT (a->>'calculation_id')::integer ORDER BY (a->>'calculation_id')::integer),'[]')
      FROM jsonb_array_elements(d.decision->'allocations') a) IS DISTINCT FROM
    (SELECT coalesce(jsonb_agg(c.id ORDER BY c.id),'[]') FROM payroll_calculations c
      WHERE c.company_id=d.company_id AND d.source_snapshot->'calculation_ids' @> jsonb_build_array(c.id)
      AND EXISTS (SELECT 1 FROM payroll_calculation_lines native_line WHERE native_line.company_id=c.company_id AND native_line.payroll_calculation_id=c.id))
    OR (SELECT coalesce(jsonb_agg(DISTINCT (src->>'payroll_calculation_line_id')::integer ORDER BY (src->>'payroll_calculation_line_id')::integer),'[]')
      FROM jsonb_array_elements(d.decision->'allocations') a CROSS JOIN LATERAL jsonb_array_elements(a->'sources') src)
      IS DISTINCT FROM (SELECT coalesce(jsonb_agg(native_line.id ORDER BY native_line.id),'[]') FROM payroll_calculation_lines native_line
        WHERE native_line.company_id=d.company_id AND d.source_snapshot->'calculation_ids' @> jsonb_build_array(native_line.payroll_calculation_id)) THEN
    RAISE EXCEPTION 'PSP allocation must cover all native earning members and sources, including zero amounts' USING ERRCODE='23514'; END IF;
  FOR allocation IN SELECT value FROM jsonb_array_elements(d.decision->'allocations') LOOP
    IF allocation->>'component' IS DISTINCT FROM 'personal_income_tax'
      OR NOT d.source_snapshot->'calculation_ids' @> jsonb_build_array((allocation->>'calculation_id')::integer)
      OR jsonb_typeof(allocation->'sources') IS DISTINCT FROM 'array' OR jsonb_array_length(allocation->'sources')=0 THEN
      RAISE EXCEPTION 'PSP allocation must identify a native monthly PIT member and its sources' USING ERRCODE='23514'; END IF;
    SELECT * INTO rate FROM payroll_statutory_rates WHERE company_id=d.company_id AND id=(allocation->>'source_rate_id')::integer;
    SELECT * INTO profile FROM payroll_employee_tax_profiles WHERE company_id=d.company_id AND id=(allocation->>'source_tax_profile_id')::integer;
    SELECT * INTO rule FROM payroll_statutory_base_rules WHERE company_id=d.company_id AND id=(allocation->>'source_base_rule_id')::integer;
    IF rate.id IS NULL OR rate.component<>'personal_income_tax' OR (rate.employee_id IS NOT NULL AND rate.employee_id<>d.employee_id)
      OR (allocation->>'source_tax_profile_id' IS NOT NULL AND (profile.id IS NULL OR profile.employee_id<>d.employee_id))
      OR (allocation->>'source_base_rule_id' IS NOT NULL AND (rule.id IS NULL OR rule.component<>'personal_income_tax')) THEN
      RAISE EXCEPTION 'PSP allocation native policy ownership mismatch' USING ERRCODE='23514'; END IF;
    gross:=0; severance:=false;
    FOR source IN SELECT value FROM jsonb_array_elements(allocation->'sources') LOOP
      SELECT * INTO l FROM payroll_calculation_lines WHERE company_id=d.company_id AND id=(source->>'payroll_calculation_line_id')::integer;
      IF l.id IS NULL OR l.payroll_calculation_id IS DISTINCT FROM (allocation->>'calculation_id')::integer
        OR (source->>'source_amount')::numeric IS NULL OR (source->>'source_amount')::numeric<0
        OR (source->>'source_amount')::numeric<>round((source->>'source_amount')::numeric,2)
        OR (source->>'income_effective_from')::date IS NULL OR (source->>'income_effective_to')::date IS NULL
        OR (source->>'income_effective_from')::date<d.income_month
        OR (source->>'income_effective_to')::date>(d.income_month+interval '1 month - 1 day')::date
        OR (source->>'income_effective_to')::date<(source->>'income_effective_from')::date
        OR (source->>'income_effective_from')::date<rate.effective_from
        OR (rate.effective_to IS NOT NULL AND (source->>'income_effective_to')::date>rate.effective_to) THEN
        RAISE EXCEPTION 'PSP allocation source must preserve native earnings, dates, rate applicability and money' USING ERRCODE='23514'; END IF;
      gross:=gross+(source->>'source_amount')::numeric;
      IF l.line_type='severance' THEN severance:=true; END IF;
    END LOOP;
    benefit:=(allocation->>'benefit_amount_applied')::numeric; before_psp:=(allocation->>'taxable_base_before_psp')::numeric; after_psp:=(allocation->>'taxable_base_after_psp')::numeric;
    expected_before:=CASE WHEN profile.category='exempt' AND rule.exemption_applies THEN 0 ELSE gross END;
    IF (allocation->>'gross_base_amount')::numeric IS DISTINCT FROM gross OR before_psp IS DISTINCT FROM expected_before
      OR benefit IS NULL OR benefit<0 OR benefit>before_psp OR benefit<>round(benefit,2)
      OR after_psp IS DISTINCT FROM before_psp-benefit OR (severance AND benefit<>0)
      OR (severance AND EXISTS (SELECT 1 FROM jsonb_array_elements(allocation->'sources') x JOIN payroll_calculation_lines y
        ON y.company_id=d.company_id AND y.id=(x->>'payroll_calculation_line_id')::integer WHERE y.line_type<>'severance')) THEN
      RAISE EXCEPTION 'PSP allocation financial amounts or excluded severance mismatch' USING ERRCODE='23514'; END IF;
    IF allocation ? 'source_line_ids' AND allocation->'source_line_ids' IS DISTINCT FROM (
      SELECT jsonb_agg(DISTINCT (value->>'payroll_calculation_line_id')::integer ORDER BY (value->>'payroll_calculation_line_id')::integer)
      FROM jsonb_array_elements(allocation->'sources')) THEN RAISE EXCEPTION 'PSP derived source IDs differ from actual source links' USING ERRCODE='23514'; END IF;
    total_benefit:=total_benefit+benefit;
  END LOOP;
  IF total_benefit IS DISTINCT FROM (d.decision#>>'{entitlement,applied}')::numeric THEN
    RAISE EXCEPTION 'PSP monthly benefit must be allocated once in full' USING ERRCODE='23514'; END IF;
  IF EXISTS (SELECT 1 FROM jsonb_array_elements(d.source_snapshot->'incomes') i
    WHERE (i->>'amount')::numeric IS DISTINCT FROM (SELECT coalesce(sum((src->>'source_amount')::numeric),0)
      FROM jsonb_array_elements(d.decision->'allocations') a CROSS JOIN LATERAL jsonb_array_elements(a->'sources') src
      WHERE src->>'payroll_calculation_line_id'=i->>'payroll_calculation_line_id')) THEN
    RAISE EXCEPTION 'PSP dated allocations must reconcile every income source exactly once' USING ERRCODE='23514'; END IF;
END $$;

CREATE FUNCTION erp_psp_decision_insert() RETURNS trigger LANGUAGE plpgsql AS $$
DECLARE context jsonb; actual_entitlement jsonb; facts jsonb; wage numeric; income_ids jsonb; selection jsonb; req payroll_tax_policy_correction_requests%ROWTYPE;
BEGIN
  PERFORM id FROM companies WHERE id=NEW.company_id FOR UPDATE;
  NEW.creation_xid:=txid_current();
  IF NEW.normative_version<>'ua-pcu169-2026-retained-20261128-v1'
    OR NEW.normative_manifest_sha256<>'93eb422cd0eeb3fe3ed07d3f0040bfff73bf64fb5b2f8b6c6297a2f6dab3dd4c'
    OR NEW.decision->>'schema' IS DISTINCT FROM 'payroll-psp-decision-v1'
    OR NEW.decision->>'normative_manifest_sha256' IS DISTINCT FROM NEW.normative_manifest_sha256
    OR NEW.decision_sha256 IS DISTINCT FROM erp_psp_digest(NEW.decision) THEN
    RAISE EXCEPTION 'PSP decision must bind the exact supported candidate provenance' USING ERRCODE='23514'; END IF;
  PERFORM erp_psp_month_source(NEW,true);
  IF EXISTS (SELECT 1 FROM payroll_statutory_results s WHERE s.company_id=NEW.company_id AND NEW.source_snapshot->'calculation_ids' @> jsonb_build_array(s.payroll_calculation_id))
    OR EXISTS (SELECT 1 FROM payroll_calculation_psp_bindings b WHERE b.company_id=NEW.company_id AND NEW.source_snapshot->'calculation_ids' @> jsonb_build_array(b.calculation_id)) THEN
    RAISE EXCEPTION 'PSP decision requires an entirely unbound employee-month before statutory results' USING ERRCODE='23514'; END IF;
  context:=erp_psp_claim_context(NEW.company_id,NEW.employee_id,NEW.income_month);
  IF NEW.source_snapshot->'claim' IS DISTINCT FROM context THEN RAISE EXCEPTION 'PSP claim context differs from exact current native documentary lineage' USING ERRCODE='23514'; END IF;
  selection:=NEW.source_snapshot->'claim_selection';
  IF selection->>'mode'='reviewed_tax_policy' THEN
    SELECT * INTO req FROM payroll_tax_policy_correction_requests WHERE company_id=NEW.company_id AND id=(selection->>'tax_policy_request_id')::integer;
    IF req.id IS NULL OR req.employee_id<>NEW.employee_id OR req.payroll_period_id<>NEW.payroll_period_id
      OR req.source_snapshot->>'schema'<>'payroll-tax-policy-source-v2' OR req.source_snapshot::jsonb->'psp_claim_context' IS DISTINCT FROM context
      OR EXISTS (SELECT 1 FROM jsonb_array_elements_text(NEW.source_snapshot->'calculation_ids') member(calculation_id) WHERE NOT EXISTS (
        SELECT 1 FROM payroll_calculation_tax_policy_bindings b WHERE b.company_id=NEW.company_id AND b.calculation_id=member.calculation_id::integer AND b.scope_id=req.id)) THEN
      RAISE EXCEPTION 'PSP reviewed correction must use its exact v2 claim context and all native scope bindings' USING ERRCODE='23514'; END IF;
  ELSIF selection->>'mode' IS DISTINCT FROM 'latest_as_of_month' THEN RAISE EXCEPTION 'Unknown native PSP claim selection mode' USING ERRCODE='23514'; END IF;
  SELECT coalesce(sum((i->>'amount')::numeric),0),coalesce(jsonb_agg(i->>'payroll_calculation_line_id' ORDER BY i->>'payroll_calculation_line_id' COLLATE "C"),'[]')
    INTO wage,income_ids FROM jsonb_array_elements(NEW.source_snapshot->'incomes') i WHERE i->>'classification' IN ('salary','sick','leave');
  IF NEW.decision->>'mode'='LEGACY_FROZEN_REPLAY' THEN
    IF context->>'entitlement_claim_id' IS NOT NULL OR jsonb_array_length(context->'lifecycle_events')<>0 THEN
      RAISE EXCEPTION 'Known authoritative PSP facts cannot be bypassed through legacy replay' USING ERRCODE='23514'; END IF;
    PERFORM erp_psp_legacy_check(NEW,wage,income_ids);
  ELSE
    IF NEW.source_snapshot->'legacy' IS DISTINCT FROM 'null'::jsonb THEN RAISE EXCEPTION 'Authoritative or no-claim decision cannot carry a legacy bypass' USING ERRCODE='23514'; END IF;
    facts:=erp_psp_context_facts(context); actual_entitlement:=erp_psp_entitlement(NEW.company_id,NEW.employee_id,facts,NEW.income_month,wage,income_ids);
    IF erp_psp_numeric_entitlement(NEW.decision->'entitlement') IS DISTINCT FROM actual_entitlement
      OR (NEW.decision->>'mode'='NO_CLAIM' AND facts IS NOT NULL)
      OR (NEW.decision->>'mode'='AUTHORITATIVE_CLAIM' AND (facts IS NULL OR (actual_entitlement->>'applied')::numeric<=0))
      OR (NEW.decision->>'mode'='INELIGIBLE' AND (facts IS NULL OR (actual_entitlement->>'applied')::numeric<>0))
      OR NEW.decision->>'mode' NOT IN ('NO_CLAIM','AUTHORITATIVE_CLAIM','INELIGIBLE') THEN
      RAISE EXCEPTION 'PSP entitlement differs from independently recomputed native category, documents, events and wage' USING ERRCODE='23514'; END IF;
  END IF;
  PERFORM erp_psp_allocations_check(NEW);
  RETURN NEW;
END $$;

CREATE FUNCTION erp_psp_binding_insert() RETURNS trigger LANGUAGE plpgsql AS $$
DECLARE d payroll_psp_monthly_decisions%ROWTYPE;
BEGIN
  PERFORM id FROM companies WHERE id=NEW.company_id FOR UPDATE;
  SELECT * INTO d FROM payroll_psp_monthly_decisions WHERE company_id=NEW.company_id AND id=NEW.decision_id;
  IF d.id IS NULL OR d.creation_xid<>txid_current() OR NOT d.source_snapshot->'calculation_ids' @> jsonb_build_array(NEW.calculation_id)
    OR EXISTS (SELECT 1 FROM payroll_statutory_results s WHERE s.company_id=NEW.company_id AND s.payroll_calculation_id=NEW.calculation_id) THEN
    RAISE EXCEPTION 'PSP binding must be a complete decision-transaction member before statutory results' USING ERRCODE='23514'; END IF;
  RETURN NEW;
END $$;

CREATE FUNCTION erp_psp_decision_complete() RETURNS trigger LANGUAGE plpgsql AS $$
DECLARE d payroll_psp_monthly_decisions%ROWTYPE; actual_ids jsonb;
BEGIN
  IF TG_TABLE_NAME='payroll_psp_monthly_decisions' THEN d:=NEW;
  ELSE SELECT * INTO d FROM payroll_psp_monthly_decisions WHERE company_id=NEW.company_id AND id=NEW.decision_id; END IF;
  SELECT jsonb_agg(calculation_id ORDER BY calculation_id) INTO actual_ids FROM payroll_calculation_psp_bindings WHERE company_id=d.company_id AND decision_id=d.id;
  IF actual_ids IS DISTINCT FROM d.source_snapshot->'calculation_ids' THEN
    RAISE EXCEPTION 'PSP decision may commit only with every employee-month calculation bound' USING ERRCODE='23514'; END IF;
  RETURN NULL;
END $$;

CREATE FUNCTION erp_psp_allocation_sources(a jsonb) RETURNS jsonb LANGUAGE sql IMMUTABLE AS $$
  SELECT coalesce(jsonb_agg(jsonb_build_object('payroll_calculation_line_id',identifier,'source_amount',amount,
    'income_effective_from',first_day,'income_effective_to',last_day) ORDER BY identifier),'[]') FROM (
    SELECT (s->>'payroll_calculation_line_id')::integer identifier,sum((s->>'source_amount')::numeric) amount,
      min((s->>'income_effective_from')::date) first_day,max((s->>'income_effective_to')::date) last_day
      FROM jsonb_array_elements(a->'sources') s GROUP BY (s->>'payroll_calculation_line_id')::integer) grouped
$$;

CREATE FUNCTION erp_psp_header_guard() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
  IF TG_OP='UPDATE' OR NEW.psp_legacy_accepted IS DISTINCT FROM false THEN
    RAISE EXCEPTION 'PSP pre-cutover witness is database-owned and cannot be created or rewritten at runtime' USING ERRCODE='23514'; END IF;
  RETURN NEW;
END $$;

CREATE FUNCTION erp_psp_line_guard() RETURNS trigger LANGUAGE plpgsql AS $$
DECLARE header payroll_statutory_results%ROWTYPE; bound integer;
BEGIN
  IF TG_OP='UPDATE' THEN RAISE EXCEPTION 'PSP result provenance is immutable' USING ERRCODE='23514'; END IF;
  SELECT * INTO header FROM payroll_statutory_results WHERE company_id=NEW.company_id AND id=NEW.payroll_statutory_result_id;
  IF header.psp_legacy_accepted THEN RAISE EXCEPTION 'Cannot append new statutory lines to a pre-cutover accepted result' USING ERRCODE='23514'; END IF;
  IF NEW.component='personal_income_tax' THEN
    SELECT decision_id INTO bound FROM payroll_calculation_psp_bindings WHERE company_id=NEW.company_id AND calculation_id=header.payroll_calculation_id;
    IF bound IS NULL OR NEW.source_psp_decision_id IS DISTINCT FROM bound THEN
      RAISE EXCEPTION 'Every fresh PIT result requires its exact authoritative monthly PSP decision, including zero benefit' USING ERRCODE='23514'; END IF;
  ELSIF NEW.source_psp_decision_id IS NOT NULL OR NEW.benefit_amount_applied<>0 THEN
    RAISE EXCEPTION 'PSP cannot be applied to non-PIT statutory components' USING ERRCODE='23514'; END IF;
  RETURN NEW;
END $$;

CREATE FUNCTION erp_psp_result_check(result_id integer, co integer) RETURNS void LANGUAGE plpgsql AS $$
DECLARE header payroll_statutory_results%ROWTYPE; d payroll_psp_monthly_decisions%ROWTYPE; line payroll_statutory_result_lines%ROWTYPE;
  allocation jsonb; actual_sources jsonb; matched integer; matched_ord integer; used bigint[]:='{}'; roword bigint; rate payroll_statutory_rates%ROWTYPE;
  expected_tax numeric; total_gross numeric;
BEGIN
  SELECT * INTO header FROM payroll_statutory_results WHERE company_id=co AND id=result_id;
  IF header.id IS NULL OR header.psp_legacy_accepted THEN RETURN; END IF;
  SELECT md.* INTO d FROM payroll_calculation_psp_bindings b JOIN payroll_psp_monthly_decisions md ON md.company_id=b.company_id AND md.id=b.decision_id
    WHERE b.company_id=co AND b.calculation_id=header.payroll_calculation_id;
  IF d.id IS NULL THEN
    RAISE EXCEPTION 'Fresh statutory result has no monthly source decision' USING ERRCODE='23514';
  END IF;
  IF NOT EXISTS (SELECT 1 FROM payroll_calculations c WHERE c.company_id=co AND c.id=header.payroll_calculation_id
      AND c.gross_amount=header.gross_amount AND c.currency_code=header.currency_code)
    OR header.employee_withholding_amount IS DISTINCT FROM (SELECT coalesce(sum(amount),0)
      FROM payroll_statutory_result_lines WHERE company_id=co AND payroll_statutory_result_id=result_id AND component<>'unified_social_contribution')
    OR header.employer_contribution_amount IS DISTINCT FROM (SELECT coalesce(sum(amount),0)
      FROM payroll_statutory_result_lines WHERE company_id=co AND payroll_statutory_result_id=result_id AND component='unified_social_contribution')
    OR header.net_amount IS DISTINCT FROM header.gross_amount-header.employee_withholding_amount
    OR (NOT EXISTS (SELECT 1 FROM payroll_calculation_lines WHERE company_id=co AND payroll_calculation_id=header.payroll_calculation_id)
      AND (header.gross_amount<>0 OR header.net_amount<>0 OR header.employee_withholding_amount<>0 OR header.employer_contribution_amount<>0
        OR EXISTS (SELECT 1 FROM payroll_statutory_result_lines WHERE company_id=co AND payroll_statutory_result_id=result_id))) THEN
    RAISE EXCEPTION 'Fresh statutory header must reconcile native earnings and all persisted tax lines' USING ERRCODE='23514'; END IF;
  PERFORM erp_psp_month_source(d,false);
  PERFORM erp_psp_allocations_check(d);
  IF d.source_snapshot->'claim' IS DISTINCT FROM erp_psp_claim_context(co,d.employee_id,d.income_month) THEN
    RAISE EXCEPTION 'Known PSP facts changed after the monthly decision; coordinated replacement is required' USING ERRCODE='23514'; END IF;
  SELECT sum(c.gross_amount) INTO total_gross FROM payroll_calculations c WHERE c.company_id=co AND d.source_snapshot->'calculation_ids' @> jsonb_build_array(c.id);
  FOR line IN SELECT * FROM payroll_statutory_result_lines WHERE company_id=co AND payroll_statutory_result_id=result_id AND component='personal_income_tax' ORDER BY line_no LOOP
    SELECT coalesce(jsonb_agg(jsonb_build_object('payroll_calculation_line_id',s.payroll_calculation_line_id,'source_amount',s.source_amount,
      'income_effective_from',s.income_effective_from,'income_effective_to',s.income_effective_to) ORDER BY s.payroll_calculation_line_id),'[]')
      INTO actual_sources FROM payroll_statutory_line_sources s WHERE s.company_id=co AND s.statutory_line_id=line.id;
    matched:=0;
    FOR allocation,roword IN SELECT value,ord FROM jsonb_array_elements(d.decision->'allocations') WITH ORDINALITY t(value,ord)
      WHERE (value->>'calculation_id')::integer=header.payroll_calculation_id LOOP
      IF NOT roword=ANY(used)
        AND (allocation->>'source_rate_id')::integer IS NOT DISTINCT FROM line.source_rate_id
        AND (allocation->>'source_tax_profile_id')::integer IS NOT DISTINCT FROM line.source_tax_profile_id
        AND (allocation->>'source_base_rule_id')::integer IS NOT DISTINCT FROM line.source_base_rule_id
        AND (allocation->>'gross_base_amount')::numeric IS NOT DISTINCT FROM line.gross_base_amount
        AND (allocation->>'benefit_amount_applied')::numeric IS NOT DISTINCT FROM line.benefit_amount_applied
        AND (allocation->>'taxable_base_after_psp')::numeric IS NOT DISTINCT FROM line.base_amount
        AND erp_psp_allocation_sources(allocation)=actual_sources THEN matched:=matched+1; matched_ord:=roword; END IF;
    END LOOP;
    SELECT * INTO rate FROM payroll_statutory_rates WHERE company_id=co AND id=line.source_rate_id;
    SELECT round(coalesce(sum((a->>'taxable_base_after_psp')::numeric) FILTER (WHERE ord<=matched_ord),0)*rate.rate,2)
      -round(coalesce(sum((a->>'taxable_base_after_psp')::numeric) FILTER (WHERE ord<matched_ord),0)*rate.rate,2)
      INTO expected_tax FROM jsonb_array_elements(d.decision->'allocations') WITH ORDINALITY t(a,ord)
      JOIN payroll_statutory_rates r ON r.company_id=co AND r.id=(a->>'source_rate_id')::integer WHERE r.rate=rate.rate;
    IF matched<>1 OR line.source_psp_decision_id IS DISTINCT FROM d.id OR line.currency_code<>'UAH'
      OR line.rate IS DISTINCT FROM rate.rate OR line.amount IS DISTINCT FROM expected_tax
      OR line.employee_gross_amount IS DISTINCT FROM total_gross THEN
      RAISE EXCEPTION 'Persisted PIT line or dated sources differ from the exact immutable monthly allocation' USING ERRCODE='23514'; END IF;
    used:=array_append(used,matched_ord::bigint);
  END LOOP;
  IF coalesce(array_length(used,1),0)<>(SELECT count(*) FROM jsonb_array_elements(d.decision->'allocations') a WHERE (a->>'calculation_id')::integer=header.payroll_calculation_id) THEN
    RAISE EXCEPTION 'Fresh statutory result omits part of its monthly PIT allocation' USING ERRCODE='23514'; END IF;
END $$;

CREATE FUNCTION erp_psp_result_complete() RETURNS trigger LANGUAGE plpgsql AS $$
DECLARE result_id integer;
BEGIN
  IF TG_TABLE_NAME='payroll_statutory_results' THEN result_id:=NEW.id;
  ELSIF TG_TABLE_NAME='payroll_statutory_result_lines' THEN result_id:=NEW.payroll_statutory_result_id;
  ELSE SELECT payroll_statutory_result_id INTO result_id FROM payroll_statutory_result_lines WHERE company_id=NEW.company_id AND id=NEW.statutory_line_id; END IF;
  PERFORM erp_psp_result_check(result_id,NEW.company_id);
  RETURN NULL;
END $$;
"""


_TAX_SOURCE_PREVIOUS = r"""
CREATE FUNCTION erp_tax_policy_source_check(req payroll_tax_policy_correction_requests, require_current boolean) RETURNS void LANGUAGE plpgsql AS $$
DECLARE snap jsonb:=req.source_snapshot::jsonb; item jsonb; actual_ids jsonb; ids jsonb;
  c payroll_calculations%ROWTYPE; p payroll_periods%ROWTYPE; old_scope integer; entry jsonb;
  native_table text; native_key text; actual_count integer; found_row boolean; recognized jsonb; expected_recognition jsonb;
  source_scopes integer[]; actual_native_ids jsonb;
BEGIN
  IF jsonb_typeof(req.payload::jsonb) IS DISTINCT FROM 'object' OR jsonb_typeof(snap) IS DISTINCT FROM 'object'
    OR snap->>'schema' IS DISTINCT FROM 'payroll-tax-policy-source-v1'
    OR (snap->>'company_id')::integer IS DISTINCT FROM req.company_id
    OR (snap->>'employee_id')::integer IS DISTINCT FROM req.employee_id
    OR (snap->>'payroll_period_id')::integer IS DISTINCT FROM req.payroll_period_id
    OR (snap->>'parent_scope_id')::integer IS DISTINCT FROM req.parent_scope_id
    OR (req.payload->>'calculation_id')::integer IS DISTINCT FROM req.calculation_id
    OR req.payload->>'request_key' IS DISTINCT FROM req.request_key
    OR encode(sha256(convert_to(erp_tax_policy_canonical(req.payload::jsonb),'UTF8')),'hex') <> req.fingerprint
    OR encode(sha256(convert_to(erp_tax_policy_canonical(snap),'UTF8')),'hex') <> req.source_sha256 THEN
    RAISE EXCEPTION 'Tax-policy source or request fingerprint mismatch' USING ERRCODE='23514';
  END IF;
  SELECT * INTO p FROM payroll_periods WHERE company_id=req.company_id AND id=req.payroll_period_id;
  IF p.id IS NULL OR (req.payload->>'correction_date')::date < p.end_date
    OR (req.payload->>'evidence_date')::date > (req.payload->>'correction_date')::date
    OR coalesce(length(trim(req.payload->>'evidence_reference')),0)=0
    OR coalesce(length(trim(req.payload->>'reason')),0)=0
    OR jsonb_typeof(req.payload::jsonb#>'{changes,profiles}') IS DISTINCT FROM 'array'
    OR jsonb_typeof(req.payload::jsonb#>'{changes,rules}') IS DISTINCT FROM 'array'
    OR jsonb_array_length(req.payload::jsonb#>'{changes,profiles}')+jsonb_array_length(req.payload::jsonb#>'{changes,rules}')=0 THEN
    RAISE EXCEPTION 'Tax-policy request requires bounded month and documentary changes' USING ERRCODE='23514';
  END IF;
  IF to_jsonb(p) IS DISTINCT FROM to_jsonb(jsonb_populate_record(NULL::payroll_periods,snap->'period'))
    OR jsonb_typeof(snap->'contracts') IS DISTINCT FROM 'array' THEN
    RAISE EXCEPTION 'Reviewed payroll period or contract evidence is missing or changed' USING ERRCODE='23514';
  END IF;
  IF (SELECT coalesce(jsonb_agg(ec.id ORDER BY ec.id),'[]'::jsonb) FROM employment_contracts ec
      WHERE ec.company_id=req.company_id AND ec.employee_id=req.employee_id AND ec.status<>'cancelled'
      AND ec.start_date<=p.end_date AND (ec.end_date IS NULL OR ec.end_date>=p.start_date))
    IS DISTINCT FROM (SELECT coalesce(jsonb_agg((value->>'id')::integer ORDER BY (value->>'id')::integer),'[]'::jsonb)
      FROM jsonb_array_elements(snap->'contracts'))
    OR EXISTS (SELECT 1 FROM jsonb_array_elements(snap->'contracts') x WHERE NOT EXISTS (
      SELECT 1 FROM employment_contracts ec WHERE ec.company_id=req.company_id AND ec.employee_id=req.employee_id
      AND ec.id=(x->>'id')::integer AND to_jsonb(ec)=to_jsonb(jsonb_populate_record(NULL::employment_contracts,x)))) THEN
    RAISE EXCEPTION 'Reviewed employee contracts differ from the complete applicable month' USING ERRCODE='23514';
  END IF;
  ids:=snap->'calculation_ids';
  IF jsonb_typeof(ids) IS DISTINCT FROM 'array' OR jsonb_typeof(snap->'calculations') IS DISTINCT FROM 'array'
    OR jsonb_array_length(ids)=0 OR NOT ids @> jsonb_build_array(req.calculation_id)
    OR ids IS DISTINCT FROM (SELECT jsonb_agg(DISTINCT value::integer ORDER BY value::integer) FROM jsonb_array_elements_text(ids))
    OR ids IS DISTINCT FROM (SELECT jsonb_agg((value->>'id')::integer ORDER BY (value->>'id')::integer) FROM jsonb_array_elements(snap->'calculations')) THEN
    RAISE EXCEPTION 'Tax-policy source membership is incomplete or duplicated' USING ERRCODE='23514';
  END IF;
  IF require_current THEN
    SELECT jsonb_agg(c1.id ORDER BY c1.id) INTO actual_ids FROM payroll_calculations c1
      JOIN employment_contracts ec ON ec.company_id=c1.company_id AND ec.id=c1.employment_contract_id
      WHERE c1.company_id=req.company_id AND c1.payroll_period_id=p.id AND ec.employee_id=req.employee_id
      AND ec.status<>'cancelled' AND ec.start_date<=p.end_date AND (ec.end_date IS NULL OR ec.end_date>=p.start_date)
      AND (c1.revision=1 OR EXISTS (SELECT 1 FROM payroll_corrections pc WHERE pc.company_id=c1.company_id AND pc.replacement_payroll_calculation_id=c1.id))
      AND NOT EXISTS (SELECT 1 FROM payroll_corrections pc WHERE pc.company_id=c1.company_id AND pc.original_payroll_calculation_id=c1.id);
    IF ids IS DISTINCT FROM actual_ids OR jsonb_array_length(ids)<>(SELECT count(*) FROM employment_contracts ec
      WHERE ec.company_id=req.company_id AND ec.employee_id=req.employee_id AND ec.status<>'cancelled'
      AND ec.start_date<=p.end_date AND (ec.end_date IS NULL OR ec.end_date>=p.start_date)) THEN
      RAISE EXCEPTION 'Tax-policy request must cover the complete current employee month' USING ERRCODE='23514';
    END IF;
  END IF;
  IF req.parent_scope_id IS NOT NULL AND NOT EXISTS (SELECT 1 FROM payroll_tax_policy_correction_requests r
    JOIN payroll_tax_policy_correction_reviews v ON v.company_id=r.company_id AND v.request_id=r.id
    WHERE r.company_id=req.company_id AND r.id=req.parent_scope_id AND r.employee_id=req.employee_id AND r.payroll_period_id=req.payroll_period_id) THEN
    RAISE EXCEPTION 'Tax-policy parent is not an approved scope of the same employee month' USING ERRCODE='23514';
  END IF;
  WITH RECURSIVE ancestors AS (
    SELECT id,parent_scope_id FROM payroll_tax_policy_correction_requests WHERE company_id=req.company_id AND id=req.parent_scope_id
    UNION ALL SELECT r.id,r.parent_scope_id FROM payroll_tax_policy_correction_requests r JOIN ancestors a ON a.parent_scope_id=r.id AND r.company_id=req.company_id)
    SELECT coalesce(array_agg(id),'{}'::integer[]) INTO source_scopes FROM ancestors;
  FOR item IN SELECT value FROM jsonb_array_elements(snap->'calculations') LOOP
    SELECT * INTO c FROM payroll_calculations WHERE company_id=req.company_id AND id=(item->>'id')::integer;
    SELECT scope_id INTO old_scope FROM payroll_calculation_tax_policy_bindings WHERE company_id=req.company_id AND calculation_id=c.id;
    IF c.id IS NULL OR c.payroll_period_id<>req.payroll_period_id OR old_scope IS DISTINCT FROM req.parent_scope_id
      OR NOT EXISTS (SELECT 1 FROM employment_contracts ec WHERE ec.company_id=c.company_id AND ec.id=c.employment_contract_id AND ec.employee_id=req.employee_id)
      OR (to_jsonb(c)-'history_creation_xid') IS DISTINCT FROM (to_jsonb(jsonb_populate_record(NULL::payroll_calculations,item))-'history_creation_xid') THEN
      RAISE EXCEPTION 'Tax-policy source calculation or parent context changed' USING ERRCODE='23514';
    END IF;
    IF jsonb_typeof(item->'lines') IS DISTINCT FROM 'array'
      OR jsonb_array_length(item->'lines')<>(SELECT count(DISTINCT value->>'id') FROM jsonb_array_elements(item->'lines'))
      OR jsonb_array_length(item->'lines')<>(SELECT count(*) FROM payroll_calculation_lines WHERE company_id=c.company_id AND payroll_calculation_id=c.id)
      OR EXISTS (SELECT 1 FROM jsonb_array_elements(item->'lines') e WHERE NOT EXISTS (SELECT 1 FROM payroll_calculation_lines l
        WHERE l.company_id=c.company_id AND l.payroll_calculation_id=c.id AND to_jsonb(l)=to_jsonb(jsonb_populate_record(NULL::payroll_calculation_lines,e))))
      OR NOT EXISTS (SELECT 1 FROM payroll_statutory_results s WHERE s.company_id=c.company_id AND s.payroll_calculation_id=c.id
        AND to_jsonb(s)=to_jsonb(jsonb_populate_record(NULL::payroll_statutory_results,item#>'{statutory,header}'))) THEN
      RAISE EXCEPTION 'Tax-policy original income or statutory evidence differs from frozen source' USING ERRCODE='23514';
    END IF;
    IF jsonb_typeof(item#>'{statutory,lines}') IS DISTINCT FROM 'array'
      OR jsonb_array_length(item#>'{statutory,lines}')<>(SELECT count(DISTINCT value->>'id') FROM jsonb_array_elements(item#>'{statutory,lines}'))
      OR jsonb_array_length(item#>'{statutory,lines}')<>(SELECT count(*) FROM payroll_statutory_result_lines l WHERE l.company_id=c.company_id AND l.payroll_statutory_result_id=(item#>>'{statutory,header,id}')::integer)
      OR EXISTS (SELECT 1 FROM jsonb_array_elements(item#>'{statutory,lines}') e WHERE NOT EXISTS (SELECT 1 FROM payroll_statutory_result_lines l
        WHERE l.company_id=c.company_id AND l.payroll_statutory_result_id=(item#>>'{statutory,header,id}')::integer
        AND to_jsonb(l)=to_jsonb(jsonb_populate_record(NULL::payroll_statutory_result_lines,e)))) THEN
      RAISE EXCEPTION 'Tax-policy original statutory lines changed' USING ERRCODE='23514';
    END IF;
    IF jsonb_typeof(item#>'{statutory,sources}') IS DISTINCT FROM 'array'
      OR jsonb_array_length(item#>'{statutory,sources}')<>(SELECT count(*) FROM payroll_statutory_line_sources x
        JOIN payroll_statutory_result_lines l ON l.company_id=x.company_id AND l.id=x.statutory_line_id
        WHERE l.company_id=c.company_id AND l.payroll_statutory_result_id=(item#>>'{statutory,header,id}')::integer)
      OR (SELECT count(DISTINCT value->>'id') FROM jsonb_array_elements(item#>'{statutory,sources}'))<>jsonb_array_length(item#>'{statutory,sources}')
      OR EXISTS (SELECT 1 FROM jsonb_array_elements(item#>'{statutory,sources}') e WHERE NOT EXISTS (
        SELECT 1 FROM payroll_statutory_line_sources x JOIN payroll_statutory_result_lines l ON l.company_id=x.company_id AND l.id=x.statutory_line_id
        WHERE l.company_id=c.company_id AND l.payroll_statutory_result_id=(item#>>'{statutory,header,id}')::integer
        AND to_jsonb(x)=to_jsonb(jsonb_populate_record(NULL::payroll_statutory_line_sources,e)))) THEN
      RAISE EXCEPTION 'Reviewed original dated statutory sources differ from persisted evidence' USING ERRCODE='23514';
    END IF;
    IF item->>'accounting_mode'='full_new_accrual' THEN
      IF item->'journal' IS DISTINCT FROM 'null'::jsonb OR EXISTS (SELECT 1 FROM journal_entries j WHERE j.company_id=c.company_id AND j.payroll_calculation_id=c.id) THEN
        RAISE EXCEPTION 'Full accrual requires an original without any accrual journal' USING ERRCODE='23514';
      END IF;
    ELSIF item->>'accounting_mode'='signed_delta' THEN
      recognized:=erp_tax_policy_recognized(c.id,c.company_id,(req.payload->>'correction_date')::date);
      IF jsonb_typeof(item->'recognition_journals') IS DISTINCT FROM 'array' THEN
        RAISE EXCEPTION 'Signed source lacks reviewed recognition ancestry' USING ERRCODE='23514';
      END IF;
      SELECT coalesce(jsonb_agg(to_jsonb(jsonb_populate_record(NULL::journal_entries,value)) ORDER BY ord),'[]'::jsonb)
        INTO expected_recognition FROM jsonb_array_elements(item->'recognition_journals') WITH ORDINALITY AS e(value,ord);
      IF recognized IS DISTINCT FROM expected_recognition OR NOT recognized @> jsonb_build_array(to_jsonb(jsonb_populate_record(NULL::journal_entries,item->'journal'))) THEN
        RAISE EXCEPTION 'Signed correction recognition history differs from reviewed source' USING ERRCODE='23514';
      END IF;
    ELSE RAISE EXCEPTION 'Unknown tax-policy accounting mode' USING ERRCODE='23514'; END IF;
  END LOOP;
  -- Native policy/evidence snapshots are rechecked before materialization.
  FOR native_key,native_table IN SELECT * FROM (VALUES
    ('profiles','payroll_employee_tax_profiles'), ('rules','payroll_statutory_base_rules'),
    ('rates','payroll_statutory_rates'), ('evidence','payroll_employee_tax_evidence')) t(k,n) LOOP
    IF jsonb_typeof(snap#>ARRAY['native_policies',native_key]) IS DISTINCT FROM 'array' THEN
      RAISE EXCEPTION 'Tax-policy source lacks native policy evidence' USING ERRCODE='23514';
    END IF;
    IF native_key='evidence' THEN
      EXECUTE format('SELECT coalesce(jsonb_agg(n.id ORDER BY n.id),''[]''::jsonb) FROM %I n WHERE company_id=$1 AND employee_id=$2',native_table)
        INTO actual_native_ids USING req.company_id,req.employee_id;
    ELSIF native_key='profiles' THEN
      EXECUTE format('SELECT coalesce(jsonb_agg(n.id ORDER BY n.id),''[]''::jsonb) FROM %I n WHERE company_id=$1 AND employee_id=$2 AND effective_from<=$4 AND (effective_to IS NULL OR effective_to>=$3) AND (correction_scope_id IS NULL OR correction_scope_id=ANY($5))',native_table)
        INTO actual_native_ids USING req.company_id,req.employee_id,p.start_date,p.end_date,source_scopes;
    ELSIF native_key='rates' THEN
      EXECUTE format('SELECT coalesce(jsonb_agg(n.id ORDER BY n.id),''[]''::jsonb) FROM %I n WHERE company_id=$1 AND (employee_id IS NULL OR employee_id=$2) AND effective_from<=$4 AND (effective_to IS NULL OR effective_to>=$3)',native_table)
        INTO actual_native_ids USING req.company_id,req.employee_id,p.start_date,p.end_date;
    ELSE
      EXECUTE format('SELECT coalesce(jsonb_agg(n.id ORDER BY n.id),''[]''::jsonb) FROM %I n WHERE company_id=$1 AND effective_from<=$3 AND (effective_to IS NULL OR effective_to>=$2) AND (correction_scope_id IS NULL OR correction_scope_id=ANY($4))',native_table)
        INTO actual_native_ids USING req.company_id,p.start_date,p.end_date,source_scopes;
    END IF;
    IF actual_native_ids IS DISTINCT FROM (SELECT coalesce(jsonb_agg((value->>'id')::integer ORDER BY (value->>'id')::integer),'[]'::jsonb)
      FROM jsonb_array_elements(snap#>ARRAY['native_policies',native_key])) THEN
      RAISE EXCEPTION 'Reviewed native policy membership changed or is incomplete' USING ERRCODE='23514';
    END IF;
    FOR entry IN SELECT value FROM jsonb_array_elements(snap#>ARRAY['native_policies',native_key]) LOOP
      EXECUTE format('SELECT EXISTS (SELECT 1 FROM %I n WHERE n.company_id=$1 AND n.id=$2 AND to_jsonb(n)=to_jsonb(jsonb_populate_record(NULL::%I,$3)))',native_table,native_table)
        INTO found_row USING req.company_id,(entry->>'id')::integer,entry;
      IF NOT found_row THEN RAISE EXCEPTION 'Reviewed native policy or evidence changed' USING ERRCODE='23514'; END IF;
    END LOOP;
  END LOOP;
END $$;
"""


_TAX_REQUEST_PREVIOUS = r"""
CREATE FUNCTION erp_tax_policy_request_insert() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
  PERFORM id FROM companies WHERE id=NEW.company_id FOR UPDATE;
  PERFORM erp_tax_policy_source_check(NEW,true);
  RETURN NEW;
END $$;
"""


_TAX_REVIEW_PREVIOUS = r"""
CREATE FUNCTION erp_tax_policy_review_insert() RETURNS trigger LANGUAGE plpgsql AS $$
DECLARE req payroll_tax_policy_correction_requests%ROWTYPE; app payroll_sick_correction_applications%ROWTYPE;
BEGIN
  NEW.creation_xid:=txid_current();
  PERFORM id FROM companies WHERE id=NEW.company_id FOR UPDATE;
  SELECT * INTO req FROM payroll_tax_policy_correction_requests WHERE company_id=NEW.company_id AND id=NEW.request_id;
  SELECT * INTO app FROM payroll_sick_correction_applications WHERE company_id=NEW.company_id AND id=NEW.application_id;
  IF req.id IS NULL OR app.id IS NULL OR app.source_kind<>'tax_policy' OR NEW.reviewed_by=req.created_by
    OR app.created_by<>req.created_by OR NEW.reviewed_fingerprint<>req.fingerprint
    OR NEW.reviewed_source_sha256<>req.source_sha256 OR app.request_fingerprint<>req.fingerprint
    OR app.reason IS DISTINCT FROM req.payload->>'reason' OR app.correction_date IS DISTINCT FROM (req.payload->>'correction_date')::date
    OR app.source_replacements::jsonb<>'{}'::jsonb THEN
    RAISE EXCEPTION 'Tax-policy application requires exact independent review' USING ERRCODE='23514';
  END IF;
  PERFORM erp_tax_policy_source_check(req,false);
  RETURN NEW;
END $$;
"""


_TAX_SOURCE_V2 = r"""
CREATE OR REPLACE FUNCTION erp_tax_policy_source_check(req payroll_tax_policy_correction_requests, require_current boolean) RETURNS void LANGUAGE plpgsql AS $$
DECLARE snap jsonb:=req.source_snapshot::jsonb; item jsonb; actual_ids jsonb; ids jsonb;
  c payroll_calculations%ROWTYPE; p payroll_periods%ROWTYPE; old_scope integer; entry jsonb;
  native_table text; native_key text; actual_count integer; found_row boolean; recognized jsonb; expected_recognition jsonb;
  source_scopes integer[]; actual_native_ids jsonb;
BEGIN
  IF jsonb_typeof(req.payload::jsonb) IS DISTINCT FROM 'object' OR jsonb_typeof(snap) IS DISTINCT FROM 'object'
    OR snap->>'schema' IS NULL OR snap->>'schema' NOT IN ('payroll-tax-policy-source-v1','payroll-tax-policy-source-v2')
    OR (snap->>'company_id')::integer IS DISTINCT FROM req.company_id
    OR (snap->>'employee_id')::integer IS DISTINCT FROM req.employee_id
    OR (snap->>'payroll_period_id')::integer IS DISTINCT FROM req.payroll_period_id
    OR (snap->>'parent_scope_id')::integer IS DISTINCT FROM req.parent_scope_id
    OR (req.payload->>'calculation_id')::integer IS DISTINCT FROM req.calculation_id
    OR req.payload->>'request_key' IS DISTINCT FROM req.request_key
    OR encode(sha256(convert_to(erp_tax_policy_canonical(req.payload::jsonb),'UTF8')),'hex') <> req.fingerprint
    OR encode(sha256(convert_to(erp_tax_policy_canonical(snap),'UTF8')),'hex') <> req.source_sha256 THEN
    RAISE EXCEPTION 'Tax-policy source or request fingerprint mismatch' USING ERRCODE='23514';
  END IF;
  IF snap->>'schema'='payroll-tax-policy-source-v1' AND NOT EXISTS (
    SELECT 1 FROM payroll_tax_policy_correction_requests existing WHERE existing.company_id=req.company_id AND existing.id=req.id
      AND existing.source_snapshot::jsonb=snap AND existing.source_sha256=req.source_sha256) THEN
    RAISE EXCEPTION 'Only existing immutable pre-cutover requests may use tax source v1' USING ERRCODE='23514'; END IF;
  SELECT * INTO p FROM payroll_periods WHERE company_id=req.company_id AND id=req.payroll_period_id;
  IF p.id IS NULL OR (req.payload->>'correction_date')::date < p.end_date
    OR (req.payload->>'evidence_date')::date > (req.payload->>'correction_date')::date
    OR coalesce(length(trim(req.payload->>'evidence_reference')),0)=0
    OR coalesce(length(trim(req.payload->>'reason')),0)=0
    OR jsonb_typeof(req.payload::jsonb#>'{changes,profiles}') IS DISTINCT FROM 'array'
    OR jsonb_typeof(req.payload::jsonb#>'{changes,rules}') IS DISTINCT FROM 'array'
    OR jsonb_array_length(req.payload::jsonb#>'{changes,profiles}')+jsonb_array_length(req.payload::jsonb#>'{changes,rules}')=0 THEN
    RAISE EXCEPTION 'Tax-policy request requires bounded month and documentary changes' USING ERRCODE='23514';
  END IF;
  IF to_jsonb(p) IS DISTINCT FROM to_jsonb(jsonb_populate_record(NULL::payroll_periods,snap->'period'))
    OR jsonb_typeof(snap->'contracts') IS DISTINCT FROM 'array' THEN
    RAISE EXCEPTION 'Reviewed payroll period or contract evidence is missing or changed' USING ERRCODE='23514';
  END IF;
  IF (SELECT coalesce(jsonb_agg(ec.id ORDER BY ec.id),'[]'::jsonb) FROM employment_contracts ec
      WHERE ec.company_id=req.company_id AND ec.employee_id=req.employee_id AND ec.status<>'cancelled'
      AND ec.start_date<=p.end_date AND (ec.end_date IS NULL OR ec.end_date>=p.start_date))
    IS DISTINCT FROM (SELECT coalesce(jsonb_agg((value->>'id')::integer ORDER BY (value->>'id')::integer),'[]'::jsonb)
      FROM jsonb_array_elements(snap->'contracts'))
    OR EXISTS (SELECT 1 FROM jsonb_array_elements(snap->'contracts') x WHERE NOT EXISTS (
      SELECT 1 FROM employment_contracts ec WHERE ec.company_id=req.company_id AND ec.employee_id=req.employee_id
      AND ec.id=(x->>'id')::integer AND to_jsonb(ec)=to_jsonb(jsonb_populate_record(NULL::employment_contracts,x)))) THEN
    RAISE EXCEPTION 'Reviewed employee contracts differ from the complete applicable month' USING ERRCODE='23514';
  END IF;
  ids:=snap->'calculation_ids';
  IF jsonb_typeof(ids) IS DISTINCT FROM 'array' OR jsonb_typeof(snap->'calculations') IS DISTINCT FROM 'array'
    OR jsonb_array_length(ids)=0 OR NOT ids @> jsonb_build_array(req.calculation_id)
    OR ids IS DISTINCT FROM (SELECT jsonb_agg(DISTINCT value::integer ORDER BY value::integer) FROM jsonb_array_elements_text(ids))
    OR ids IS DISTINCT FROM (SELECT jsonb_agg((value->>'id')::integer ORDER BY (value->>'id')::integer) FROM jsonb_array_elements(snap->'calculations')) THEN
    RAISE EXCEPTION 'Tax-policy source membership is incomplete or duplicated' USING ERRCODE='23514';
  END IF;
  IF require_current THEN
    SELECT jsonb_agg(c1.id ORDER BY c1.id) INTO actual_ids FROM payroll_calculations c1
      JOIN employment_contracts ec ON ec.company_id=c1.company_id AND ec.id=c1.employment_contract_id
      WHERE c1.company_id=req.company_id AND c1.payroll_period_id=p.id AND ec.employee_id=req.employee_id
      AND ec.status<>'cancelled' AND ec.start_date<=p.end_date AND (ec.end_date IS NULL OR ec.end_date>=p.start_date)
      AND (c1.revision=1 OR EXISTS (SELECT 1 FROM payroll_corrections pc WHERE pc.company_id=c1.company_id AND pc.replacement_payroll_calculation_id=c1.id))
      AND NOT EXISTS (SELECT 1 FROM payroll_corrections pc WHERE pc.company_id=c1.company_id AND pc.original_payroll_calculation_id=c1.id);
    IF ids IS DISTINCT FROM actual_ids OR jsonb_array_length(ids)<>(SELECT count(*) FROM employment_contracts ec
      WHERE ec.company_id=req.company_id AND ec.employee_id=req.employee_id AND ec.status<>'cancelled'
      AND ec.start_date<=p.end_date AND (ec.end_date IS NULL OR ec.end_date>=p.start_date)) THEN
      RAISE EXCEPTION 'Tax-policy request must cover the complete current employee month' USING ERRCODE='23514';
    END IF;
  END IF;
  IF req.parent_scope_id IS NOT NULL AND NOT EXISTS (SELECT 1 FROM payroll_tax_policy_correction_requests r
    JOIN payroll_tax_policy_correction_reviews v ON v.company_id=r.company_id AND v.request_id=r.id
    WHERE r.company_id=req.company_id AND r.id=req.parent_scope_id AND r.employee_id=req.employee_id AND r.payroll_period_id=req.payroll_period_id) THEN
    RAISE EXCEPTION 'Tax-policy parent is not an approved scope of the same employee month' USING ERRCODE='23514';
  END IF;
  WITH RECURSIVE ancestors AS (
    SELECT id,parent_scope_id FROM payroll_tax_policy_correction_requests WHERE company_id=req.company_id AND id=req.parent_scope_id
    UNION ALL SELECT r.id,r.parent_scope_id FROM payroll_tax_policy_correction_requests r JOIN ancestors a ON a.parent_scope_id=r.id AND r.company_id=req.company_id)
    SELECT coalesce(array_agg(id),'{}'::integer[]) INTO source_scopes FROM ancestors;
  FOR item IN SELECT value FROM jsonb_array_elements(snap->'calculations') LOOP
    SELECT * INTO c FROM payroll_calculations WHERE company_id=req.company_id AND id=(item->>'id')::integer;
    SELECT scope_id INTO old_scope FROM payroll_calculation_tax_policy_bindings WHERE company_id=req.company_id AND calculation_id=c.id;
    IF c.id IS NULL OR c.payroll_period_id<>req.payroll_period_id OR old_scope IS DISTINCT FROM req.parent_scope_id
      OR NOT EXISTS (SELECT 1 FROM employment_contracts ec WHERE ec.company_id=c.company_id AND ec.id=c.employment_contract_id AND ec.employee_id=req.employee_id)
      OR (to_jsonb(c)-'history_creation_xid') IS DISTINCT FROM (to_jsonb(jsonb_populate_record(NULL::payroll_calculations,item))-'history_creation_xid') THEN
      RAISE EXCEPTION 'Tax-policy source calculation or parent context changed' USING ERRCODE='23514';
    END IF;
    IF jsonb_typeof(item->'lines') IS DISTINCT FROM 'array'
      OR jsonb_array_length(item->'lines')<>(SELECT count(DISTINCT value->>'id') FROM jsonb_array_elements(item->'lines'))
      OR jsonb_array_length(item->'lines')<>(SELECT count(*) FROM payroll_calculation_lines WHERE company_id=c.company_id AND payroll_calculation_id=c.id)
      OR EXISTS (SELECT 1 FROM jsonb_array_elements(item->'lines') e WHERE NOT EXISTS (SELECT 1 FROM payroll_calculation_lines l
        WHERE l.company_id=c.company_id AND l.payroll_calculation_id=c.id AND to_jsonb(l)=to_jsonb(jsonb_populate_record(NULL::payroll_calculation_lines,e))))
      OR NOT EXISTS (SELECT 1 FROM payroll_statutory_results s WHERE s.company_id=c.company_id AND s.payroll_calculation_id=c.id
        AND ((snap->>'schema'='payroll-tax-policy-source-v1' AND s.psp_legacy_accepted
          AND NOT (item#>'{statutory,header}') ? 'psp_legacy_accepted'
          AND (to_jsonb(s)-'psp_legacy_accepted')=(to_jsonb(jsonb_populate_record(NULL::payroll_statutory_results,item#>'{statutory,header}'))-'psp_legacy_accepted'))
        OR (snap->>'schema'='payroll-tax-policy-source-v2' AND (item#>'{statutory,header}') ? 'psp_legacy_accepted'
          AND to_jsonb(s)=to_jsonb(jsonb_populate_record(NULL::payroll_statutory_results,item#>'{statutory,header}'))))) THEN
      RAISE EXCEPTION 'Tax-policy original income or statutory evidence differs from frozen source' USING ERRCODE='23514';
    END IF;
    IF jsonb_typeof(item#>'{statutory,lines}') IS DISTINCT FROM 'array'
      OR jsonb_array_length(item#>'{statutory,lines}')<>(SELECT count(DISTINCT value->>'id') FROM jsonb_array_elements(item#>'{statutory,lines}'))
      OR jsonb_array_length(item#>'{statutory,lines}')<>(SELECT count(*) FROM payroll_statutory_result_lines l WHERE l.company_id=c.company_id AND l.payroll_statutory_result_id=(item#>>'{statutory,header,id}')::integer)
      OR EXISTS (SELECT 1 FROM jsonb_array_elements(item#>'{statutory,lines}') e WHERE NOT EXISTS (SELECT 1 FROM payroll_statutory_result_lines l
        WHERE l.company_id=c.company_id AND l.payroll_statutory_result_id=(item#>>'{statutory,header,id}')::integer
        AND to_jsonb(l)=to_jsonb(jsonb_populate_record(NULL::payroll_statutory_result_lines,e))
        AND ((snap->>'schema'='payroll-tax-policy-source-v1' AND l.source_psp_decision_id IS NULL AND NOT e ? 'source_psp_decision_id')
          OR (snap->>'schema'='payroll-tax-policy-source-v2' AND e ? 'source_psp_decision_id')))) THEN
      RAISE EXCEPTION 'Tax-policy original statutory lines changed' USING ERRCODE='23514';
    END IF;
    IF jsonb_typeof(item#>'{statutory,sources}') IS DISTINCT FROM 'array'
      OR jsonb_array_length(item#>'{statutory,sources}')<>(SELECT count(*) FROM payroll_statutory_line_sources x
        JOIN payroll_statutory_result_lines l ON l.company_id=x.company_id AND l.id=x.statutory_line_id
        WHERE l.company_id=c.company_id AND l.payroll_statutory_result_id=(item#>>'{statutory,header,id}')::integer)
      OR (SELECT count(DISTINCT value->>'id') FROM jsonb_array_elements(item#>'{statutory,sources}'))<>jsonb_array_length(item#>'{statutory,sources}')
      OR EXISTS (SELECT 1 FROM jsonb_array_elements(item#>'{statutory,sources}') e WHERE NOT EXISTS (
        SELECT 1 FROM payroll_statutory_line_sources x JOIN payroll_statutory_result_lines l ON l.company_id=x.company_id AND l.id=x.statutory_line_id
        WHERE l.company_id=c.company_id AND l.payroll_statutory_result_id=(item#>>'{statutory,header,id}')::integer
        AND to_jsonb(x)=to_jsonb(jsonb_populate_record(NULL::payroll_statutory_line_sources,e)))) THEN
      RAISE EXCEPTION 'Reviewed original dated statutory sources differ from persisted evidence' USING ERRCODE='23514';
    END IF;
    IF item->>'accounting_mode'='full_new_accrual' THEN
      IF item->'journal' IS DISTINCT FROM 'null'::jsonb OR EXISTS (SELECT 1 FROM journal_entries j WHERE j.company_id=c.company_id AND j.payroll_calculation_id=c.id) THEN
        RAISE EXCEPTION 'Full accrual requires an original without any accrual journal' USING ERRCODE='23514';
      END IF;
    ELSIF item->>'accounting_mode'='signed_delta' THEN
      recognized:=erp_tax_policy_recognized(c.id,c.company_id,(req.payload->>'correction_date')::date);
      IF jsonb_typeof(item->'recognition_journals') IS DISTINCT FROM 'array' THEN
        RAISE EXCEPTION 'Signed source lacks reviewed recognition ancestry' USING ERRCODE='23514';
      END IF;
      SELECT coalesce(jsonb_agg(to_jsonb(jsonb_populate_record(NULL::journal_entries,value)) ORDER BY ord),'[]'::jsonb)
        INTO expected_recognition FROM jsonb_array_elements(item->'recognition_journals') WITH ORDINALITY AS e(value,ord);
      IF recognized IS DISTINCT FROM expected_recognition OR NOT recognized @> jsonb_build_array(to_jsonb(jsonb_populate_record(NULL::journal_entries,item->'journal'))) THEN
        RAISE EXCEPTION 'Signed correction recognition history differs from reviewed source' USING ERRCODE='23514';
      END IF;
    ELSE RAISE EXCEPTION 'Unknown tax-policy accounting mode' USING ERRCODE='23514'; END IF;
  END LOOP;
  IF snap->>'schema'='payroll-tax-policy-source-v2' THEN
    IF snap->'psp_claim_context' IS DISTINCT FROM erp_psp_claim_context(req.company_id,req.employee_id,p.start_date) THEN
      RAISE EXCEPTION 'Tax source v2 requires exact current independently reviewed PSP claim context' USING ERRCODE='23514'; END IF;
    FOR item IN SELECT value FROM jsonb_array_elements(snap->'calculations') LOOP
      IF NOT item ? 'psp_binding' OR NOT item ? 'psp_decision' THEN
        RAISE EXCEPTION 'Tax source v2 cannot omit PSP binding/decision provenance' USING ERRCODE='23514'; END IF;
      IF EXISTS (SELECT 1 FROM payroll_calculation_psp_bindings b WHERE b.company_id=req.company_id AND b.calculation_id=(item->>'id')::integer) THEN
        IF NOT EXISTS (SELECT 1 FROM payroll_calculation_psp_bindings b JOIN payroll_psp_monthly_decisions d ON d.company_id=b.company_id AND d.id=b.decision_id
          WHERE b.company_id=req.company_id AND b.calculation_id=(item->>'id')::integer
            AND to_jsonb(b)=to_jsonb(jsonb_populate_record(NULL::payroll_calculation_psp_bindings,item->'psp_binding'))
            AND to_jsonb(d)=to_jsonb(jsonb_populate_record(NULL::payroll_psp_monthly_decisions,item->'psp_decision'))) THEN
          RAISE EXCEPTION 'Tax source v2 PSP decision differs from actual immutable original provenance' USING ERRCODE='23514'; END IF;
      ELSIF item->'psp_binding' IS DISTINCT FROM 'null'::jsonb OR item->'psp_decision' IS DISTINCT FROM 'null'::jsonb THEN
        RAISE EXCEPTION 'Tax source v2 invents a PSP binding for an unbound original' USING ERRCODE='23514'; END IF;
    END LOOP;
  END IF;
  -- Native policy/evidence snapshots are rechecked before materialization.
  FOR native_key,native_table IN SELECT * FROM (VALUES
    ('profiles','payroll_employee_tax_profiles'), ('rules','payroll_statutory_base_rules'),
    ('rates','payroll_statutory_rates'), ('evidence','payroll_employee_tax_evidence')) t(k,n) LOOP
    IF jsonb_typeof(snap#>ARRAY['native_policies',native_key]) IS DISTINCT FROM 'array' THEN
      RAISE EXCEPTION 'Tax-policy source lacks native policy evidence' USING ERRCODE='23514';
    END IF;
    IF native_key='evidence' THEN
      EXECUTE format('SELECT coalesce(jsonb_agg(n.id ORDER BY n.id),''[]''::jsonb) FROM %I n WHERE company_id=$1 AND employee_id=$2',native_table)
        INTO actual_native_ids USING req.company_id,req.employee_id;
    ELSIF native_key='profiles' THEN
      EXECUTE format('SELECT coalesce(jsonb_agg(n.id ORDER BY n.id),''[]''::jsonb) FROM %I n WHERE company_id=$1 AND employee_id=$2 AND effective_from<=$4 AND (effective_to IS NULL OR effective_to>=$3) AND (correction_scope_id IS NULL OR correction_scope_id=ANY($5))',native_table)
        INTO actual_native_ids USING req.company_id,req.employee_id,p.start_date,p.end_date,source_scopes;
    ELSIF native_key='rates' THEN
      EXECUTE format('SELECT coalesce(jsonb_agg(n.id ORDER BY n.id),''[]''::jsonb) FROM %I n WHERE company_id=$1 AND (employee_id IS NULL OR employee_id=$2) AND effective_from<=$4 AND (effective_to IS NULL OR effective_to>=$3)',native_table)
        INTO actual_native_ids USING req.company_id,req.employee_id,p.start_date,p.end_date;
    ELSE
      EXECUTE format('SELECT coalesce(jsonb_agg(n.id ORDER BY n.id),''[]''::jsonb) FROM %I n WHERE company_id=$1 AND effective_from<=$3 AND (effective_to IS NULL OR effective_to>=$2) AND (correction_scope_id IS NULL OR correction_scope_id=ANY($4))',native_table)
        INTO actual_native_ids USING req.company_id,p.start_date,p.end_date,source_scopes;
    END IF;
    IF actual_native_ids IS DISTINCT FROM (SELECT coalesce(jsonb_agg((value->>'id')::integer ORDER BY (value->>'id')::integer),'[]'::jsonb)
      FROM jsonb_array_elements(snap#>ARRAY['native_policies',native_key])) THEN
      RAISE EXCEPTION 'Reviewed native policy membership changed or is incomplete' USING ERRCODE='23514';
    END IF;
    FOR entry IN SELECT value FROM jsonb_array_elements(snap#>ARRAY['native_policies',native_key]) LOOP
      EXECUTE format('SELECT EXISTS (SELECT 1 FROM %I n WHERE n.company_id=$1 AND n.id=$2 AND to_jsonb(n)=to_jsonb(jsonb_populate_record(NULL::%I,$3)))',native_table,native_table)
        INTO found_row USING req.company_id,(entry->>'id')::integer,entry;
      IF NOT found_row THEN RAISE EXCEPTION 'Reviewed native policy or evidence changed' USING ERRCODE='23514'; END IF;
    END LOOP;
  END LOOP;
END $$;
"""


_TAX_REQUEST_V2 = r"""
CREATE OR REPLACE FUNCTION erp_tax_policy_request_insert() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
  PERFORM id FROM companies WHERE id=NEW.company_id FOR UPDATE;
  IF NEW.source_snapshot->>'schema' IS DISTINCT FROM 'payroll-tax-policy-source-v2' THEN
    RAISE EXCEPTION 'New tax-policy corrections require source v2 and current PSP evidence' USING ERRCODE='23514'; END IF;
  PERFORM erp_tax_policy_source_check(NEW,true);
  RETURN NEW;
END $$;
"""


_TAX_REVIEW_V2 = r"""
CREATE OR REPLACE FUNCTION erp_tax_policy_review_insert() RETURNS trigger LANGUAGE plpgsql AS $$
DECLARE req payroll_tax_policy_correction_requests%ROWTYPE; app payroll_sick_correction_applications%ROWTYPE;
BEGIN
  NEW.creation_xid:=txid_current();
  PERFORM id FROM companies WHERE id=NEW.company_id FOR UPDATE;
  SELECT * INTO req FROM payroll_tax_policy_correction_requests WHERE company_id=NEW.company_id AND id=NEW.request_id;
  SELECT * INTO app FROM payroll_sick_correction_applications WHERE company_id=NEW.company_id AND id=NEW.application_id;
  IF req.id IS NULL OR app.id IS NULL OR app.source_kind<>'tax_policy' OR NEW.reviewed_by=req.created_by
    OR app.created_by<>req.created_by OR NEW.reviewed_fingerprint<>req.fingerprint
    OR NEW.reviewed_source_sha256<>req.source_sha256 OR app.request_fingerprint<>req.fingerprint
    OR app.reason IS DISTINCT FROM req.payload->>'reason' OR app.correction_date IS DISTINCT FROM (req.payload->>'correction_date')::date
    OR app.source_replacements::jsonb<>'{}'::jsonb THEN
    RAISE EXCEPTION 'Tax-policy application requires exact independent review' USING ERRCODE='23514';
  END IF;
  IF req.source_snapshot->>'schema' IS DISTINCT FROM 'payroll-tax-policy-source-v2' THEN
    RAISE EXCEPTION 'Pending tax source v1 requires a new v2 request and fresh independent review after PSP cutover' USING ERRCODE='23514'; END IF;
  PERFORM erp_tax_policy_source_check(req,false);
  RETURN NEW;
END $$;
"""

_AUX_FUNCTIONS = r"""
CREATE FUNCTION erp_psp_immutable() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
  RAISE EXCEPTION 'Native PSP documentary facts, reviews, decisions and bindings are append-only' USING ERRCODE='23514';
END $$;
"""

_INSERT_FUNCTIONS = (
    ('payroll_psp_documents', 'erp_psp_document_insert'),
    ('payroll_psp_claims', 'erp_psp_claim_insert'),
    ('payroll_psp_claim_reviews', 'erp_psp_review_insert'),
    ('payroll_psp_monthly_decisions', 'erp_psp_decision_insert'),
    ('payroll_calculation_psp_bindings', 'erp_psp_binding_insert'),
)
_RESULT_TABLES = ('payroll_statutory_results', 'payroll_statutory_result_lines', 'payroll_statutory_line_sources')
_FUNCTION_SIGNATURES = (
    'erp_psp_digest(jsonb)', 'erp_psp_keys(jsonb,text[])',
    'erp_psp_document_body(payroll_psp_documents)', 'erp_psp_document_check(payroll_psp_documents)',
    'erp_psp_document_insert()', 'erp_psp_claim_manifest(payroll_psp_claims)', 'erp_psp_claim_insert()',
    'erp_psp_document_set(integer,integer,jsonb,text,date,jsonb,boolean,date)',
    'erp_psp_candidate(text,numeric,numeric,numeric,text,jsonb,jsonb)',
    'erp_psp_ground(integer,integer,jsonb,jsonb,date,numeric)',
    'erp_psp_entitlement(integer,integer,jsonb,date,numeric,jsonb)', 'erp_psp_numeric_entitlement(jsonb)',
    'erp_psp_facts_check(payroll_psp_claims)', 'erp_psp_review_insert()', 'erp_psp_event_effective(jsonb)',
    'erp_psp_event_extension(jsonb,jsonb)', 'erp_psp_review_snapshot(payroll_psp_claim_reviews)',
    'erp_psp_claim_context(integer,integer,date)', 'erp_psp_context_facts(jsonb)',
    'erp_psp_month_source(payroll_psp_monthly_decisions,boolean)',
    'erp_psp_legacy_check(payroll_psp_monthly_decisions,numeric,jsonb)',
    'erp_psp_allocations_check(payroll_psp_monthly_decisions)', 'erp_psp_decision_insert()',
    'erp_psp_binding_insert()', 'erp_psp_decision_complete()', 'erp_psp_allocation_sources(jsonb)',
    'erp_psp_header_guard()', 'erp_psp_line_guard()', 'erp_psp_result_check(integer,integer)',
    'erp_psp_result_complete()', 'erp_psp_immutable()',
)


def _execute_function_block(block):
    # asyncpg executes one top-level statement at a time; semicolons inside a
    # PL/pgSQL body belong to that single CREATE FUNCTION statement.
    import re
    for statement in re.split(r'\n(?=CREATE (?:OR REPLACE )?FUNCTION )', block.strip()):
        if statement.strip():
            op.execute(statement)


def upgrade():
    create_native_tables()
    add_native_provenance_fields()
    _execute_function_block(_FUNCTIONS)
    _execute_function_block(_AUX_FUNCTIONS)
    for statement in (_TAX_SOURCE_V2, _TAX_REQUEST_V2, _TAX_REVIEW_V2):
        op.execute(statement)
    for table, function in _INSERT_FUNCTIONS:
        op.execute(f'CREATE TRIGGER psp_insert BEFORE INSERT ON {table} FOR EACH ROW EXECUTE FUNCTION {function}()')
        op.execute(f'CREATE TRIGGER psp_immutable BEFORE UPDATE OR DELETE ON {table} FOR EACH ROW EXECUTE FUNCTION erp_psp_immutable()')
        op.execute(f'CREATE TRIGGER psp_truncate BEFORE TRUNCATE ON {table} FOR EACH STATEMENT EXECUTE FUNCTION erp_psp_immutable()')
    for table in ('payroll_psp_monthly_decisions', 'payroll_calculation_psp_bindings'):
        op.execute(f'CREATE CONSTRAINT TRIGGER psp_complete AFTER INSERT ON {table} DEFERRABLE INITIALLY DEFERRED FOR EACH ROW EXECUTE FUNCTION erp_psp_decision_complete()')
    op.execute('CREATE TRIGGER psp_cutover_insert BEFORE INSERT ON payroll_statutory_results FOR EACH ROW EXECUTE FUNCTION erp_psp_header_guard()')
    op.execute('CREATE TRIGGER psp_cutover_update BEFORE UPDATE OF psp_legacy_accepted ON payroll_statutory_results FOR EACH ROW EXECUTE FUNCTION erp_psp_header_guard()')
    op.execute('CREATE TRIGGER psp_line_insert BEFORE INSERT ON payroll_statutory_result_lines FOR EACH ROW EXECUTE FUNCTION erp_psp_line_guard()')
    op.execute('CREATE TRIGGER psp_line_provenance_update BEFORE UPDATE OF source_psp_decision_id ON payroll_statutory_result_lines FOR EACH ROW EXECUTE FUNCTION erp_psp_line_guard()')
    for table in _RESULT_TABLES:
        op.execute(f'CREATE CONSTRAINT TRIGGER psp_result_complete AFTER INSERT ON {table} DEFERRABLE INITIALLY DEFERRED FOR EACH ROW EXECUTE FUNCTION erp_psp_result_complete()')
    tables = ','.join(TABLES)
    sequences = ','.join(f'{name}_id_seq' for name in TABLES)
    op.execute(f"""DO $$ BEGIN IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname='erp_user') THEN
      GRANT SELECT, INSERT ON {tables} TO erp_user;
      REVOKE UPDATE, DELETE, TRUNCATE ON {tables} FROM erp_user;
      GRANT USAGE, SELECT ON SEQUENCE {sequences} TO erp_user;
    END IF; END $$""")


def downgrade():
    op.execute('LOCK TABLE '+','.join((*TABLES, 'payroll_statutory_results', 'payroll_statutory_result_lines',
        'payroll_tax_policy_correction_requests'))+' IN ACCESS EXCLUSIVE MODE')
    history = ' OR '.join(f'EXISTS (SELECT 1 FROM {table})' for table in TABLES)
    history += " OR EXISTS (SELECT 1 FROM payroll_statutory_results WHERE NOT psp_legacy_accepted)"
    history += " OR EXISTS (SELECT 1 FROM payroll_statutory_result_lines WHERE source_psp_decision_id IS NOT NULL)"
    history += " OR EXISTS (SELECT 1 FROM payroll_tax_policy_correction_requests WHERE source_snapshot->>'schema'='payroll-tax-policy-source-v2')"
    if op.get_bind().scalar(sa.text('SELECT '+history)):
        raise RuntimeError('Cannot discard PSP documents, factual review, monthly provenance or post-cutover financial history')
    for table in _RESULT_TABLES:
        op.execute(f'DROP TRIGGER psp_result_complete ON {table}')
    for trigger, table in (
        ('psp_cutover_insert', 'payroll_statutory_results'), ('psp_cutover_update', 'payroll_statutory_results'),
        ('psp_line_insert', 'payroll_statutory_result_lines'), ('psp_line_provenance_update', 'payroll_statutory_result_lines'),
    ):
        op.execute(f'DROP TRIGGER {trigger} ON {table}')
    for table in ('payroll_psp_monthly_decisions', 'payroll_calculation_psp_bindings'):
        op.execute(f'DROP TRIGGER psp_complete ON {table}')
    for table in TABLES:
        for trigger in ('psp_insert', 'psp_immutable', 'psp_truncate'):
            op.execute(f'DROP TRIGGER {trigger} ON {table}')
    # Explicit restoration, without function rename or historical JSON rewrites.
    for statement in (_TAX_SOURCE_PREVIOUS, _TAX_REQUEST_PREVIOUS, _TAX_REVIEW_PREVIOUS):
        op.execute(statement.replace('CREATE FUNCTION ', 'CREATE OR REPLACE FUNCTION ', 1))
    for signature in reversed(_FUNCTION_SIGNATURES):
        op.execute('DROP FUNCTION '+signature)
    op.drop_constraint('ck_psrl_psp_component', 'payroll_statutory_result_lines', type_='check')
    op.drop_constraint('fk_psrl_psp_decision', 'payroll_statutory_result_lines', type_='foreignkey')
    op.drop_column('payroll_statutory_result_lines', 'source_psp_decision_id')
    op.drop_column('payroll_statutory_results', 'psp_legacy_accepted')
    for table in reversed(TABLES):
        op.drop_table(table)

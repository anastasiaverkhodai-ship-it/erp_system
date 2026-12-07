"""Append-only, independently reviewed employee-month tax-policy corrections.

Revision ID: p13taxpol261207
Revises: p13cal261207

A request is the scope. Its review seals native policy materialization to the
review transaction; subsequent payroll revisions may only inherit its binding.
Existing policy rows and historical earning/statutory rows are never rewritten.
"""
from alembic import op
import sqlalchemy as sa

revision = 'p13taxpol261207'
down_revision = 'p13cal261207'
branch_labels = None
depends_on = None

REQUEST = 'payroll_tax_policy_correction_requests'
REVIEW = 'payroll_tax_policy_correction_reviews'
BINDING = 'payroll_calculation_tax_policy_bindings'
NATIVE = (('payroll_employee_tax_profiles', 'tax_profile'),
          ('payroll_statutory_base_rules', 'tax_base_rule'))


def _source_kind(include_tax):
    kinds = "'leave','attendance','severance'" + (",'tax_policy'" if include_tax else '')
    op.drop_constraint('ck_payroll_correction_source_kind', 'payroll_sick_correction_applications', type_='check')
    op.create_check_constraint('ck_payroll_correction_source_kind', 'payroll_sick_correction_applications',
        "(source_kind='sick' AND original_sick_id IS NOT NULL AND replacement_sick_id IS NOT NULL) "
        f"OR (source_kind IN ({kinds}) AND original_sick_id IS NULL AND replacement_sick_id IS NULL)")


def upgrade():
    op.create_table(REQUEST,
        sa.Column('id', sa.Integer(), primary_key=True),
        sa.Column('company_id', sa.Integer(), sa.ForeignKey('companies.id'), nullable=False),
        sa.Column('employee_id', sa.Integer(), nullable=False),
        sa.Column('payroll_period_id', sa.Integer(), nullable=False),
        sa.Column('calculation_id', sa.Integer(), nullable=False),
        sa.Column('request_key', sa.String(100), nullable=False),
        sa.Column('fingerprint', sa.String(64), nullable=False),
        sa.Column('payload', sa.JSON(), nullable=False),
        sa.Column('source_snapshot', sa.JSON(), nullable=False),
        sa.Column('source_sha256', sa.String(64), nullable=False),
        sa.Column('parent_scope_id', sa.Integer(), nullable=True),
        sa.Column('created_by', sa.Integer(), sa.ForeignKey('users.id'), nullable=False),
        sa.Column('created_at', sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.UniqueConstraint('company_id', 'id', name='uq_tax_policy_request_company'),
        sa.UniqueConstraint('company_id', 'request_key', name='uq_tax_policy_request_key'),
        sa.ForeignKeyConstraint(['company_id','employee_id'], ['employees.company_id','employees.id'], name='fk_tax_policy_request_employee'),
        sa.ForeignKeyConstraint(['company_id','payroll_period_id'], ['payroll_periods.company_id','payroll_periods.id'], name='fk_tax_policy_request_period'),
        sa.ForeignKeyConstraint(['company_id','calculation_id'], ['payroll_calculations.company_id','payroll_calculations.id'], name='fk_tax_policy_request_calculation'),
        sa.ForeignKeyConstraint(['company_id','parent_scope_id'], [REQUEST+'.company_id',REQUEST+'.id'], name='fk_tax_policy_request_parent'),
        sa.CheckConstraint('parent_scope_id IS NULL OR parent_scope_id <> id', name='ck_tax_policy_request_parent'),
        sa.CheckConstraint('length(trim(request_key)) > 0', name='ck_tax_policy_request_key'),
        sa.CheckConstraint("fingerprint ~ '^[0-9a-f]{64}$' AND source_sha256 ~ '^[0-9a-f]{64}$'", name='ck_tax_policy_request_fingerprints'))
    op.create_table(REVIEW,
        sa.Column('id', sa.Integer(), primary_key=True),
        sa.Column('company_id', sa.Integer(), sa.ForeignKey('companies.id'), nullable=False),
        sa.Column('request_id', sa.Integer(), nullable=False),
        sa.Column('application_id', sa.Integer(), nullable=False),
        sa.Column('reviewed_by', sa.Integer(), sa.ForeignKey('users.id'), nullable=False),
        sa.Column('reviewed_at', sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column('reviewed_fingerprint', sa.String(64), nullable=False),
        sa.Column('reviewed_source_sha256', sa.String(64), nullable=False),
        sa.Column('creation_xid', sa.BigInteger(), nullable=False, server_default=sa.text('txid_current()')),
        sa.UniqueConstraint('company_id','id', name='uq_tax_policy_review_company'),
        sa.UniqueConstraint('company_id','request_id', name='uq_tax_policy_review_request'),
        sa.UniqueConstraint('company_id','application_id', name='uq_tax_policy_review_application'),
        sa.ForeignKeyConstraint(['company_id','request_id'], [REQUEST+'.company_id',REQUEST+'.id'], name='fk_tax_policy_review_request'),
        sa.ForeignKeyConstraint(['company_id','application_id'], ['payroll_sick_correction_applications.company_id','payroll_sick_correction_applications.id'], name='fk_tax_policy_review_application'),
        sa.CheckConstraint("reviewed_fingerprint ~ '^[0-9a-f]{64}$' AND reviewed_source_sha256 ~ '^[0-9a-f]{64}$'", name='ck_tax_policy_review_fingerprints'))
    op.create_table(BINDING,
        sa.Column('id', sa.Integer(), primary_key=True),
        sa.Column('company_id', sa.Integer(), sa.ForeignKey('companies.id'), nullable=False),
        sa.Column('calculation_id', sa.Integer(), nullable=False),
        sa.Column('scope_id', sa.Integer(), nullable=False),
        sa.UniqueConstraint('company_id','id', name='uq_tax_policy_binding_company'),
        sa.UniqueConstraint('company_id','calculation_id', name='uq_tax_policy_binding_calculation'),
        sa.ForeignKeyConstraint(['company_id','calculation_id'], ['payroll_calculations.company_id','payroll_calculations.id'], name='fk_tax_policy_binding_calculation'),
        sa.ForeignKeyConstraint(['company_id','scope_id'], [REQUEST+'.company_id',REQUEST+'.id'], name='fk_tax_policy_binding_scope'))
    for table, prefix in NATIVE:
        op.add_column(table, sa.Column('correction_scope_id', sa.Integer(), nullable=True))
        op.add_column(table, sa.Column('supersedes_id', sa.Integer(), nullable=True))
        op.create_foreign_key('fk_'+prefix+'_correction_scope', table, REQUEST, ['company_id','correction_scope_id'], ['company_id','id'])
        op.create_foreign_key('fk_'+prefix+'_supersedes', table, table, ['company_id','supersedes_id'], ['company_id','id'])
        op.create_check_constraint('ck_'+prefix+'_supersedes', table,
            'supersedes_id IS NULL OR (correction_scope_id IS NOT NULL AND supersedes_id <> id)')
    _source_kind(True)
    # One statement per execution also supports asyncpg fixture connections.
    for function_body in _FUNCTIONS.split("\nCREATE FUNCTION "):
        if function_body.strip():
            op.execute("CREATE FUNCTION " + function_body.strip())
    for table in (REQUEST, REVIEW, BINDING):
        op.execute(f'CREATE TRIGGER tax_policy_immutable BEFORE UPDATE OR DELETE ON {table} FOR EACH ROW EXECUTE FUNCTION erp_sick_application_immutable()')
        op.execute(f'CREATE TRIGGER tax_policy_truncate BEFORE TRUNCATE ON {table} FOR EACH STATEMENT EXECUTE FUNCTION erp_sick_application_immutable()')
    for table, function in ((REQUEST, 'request'), (REVIEW, 'review'), (BINDING, 'binding')):
        op.execute(f'CREATE TRIGGER tax_policy_insert BEFORE INSERT ON {table} FOR EACH ROW EXECUTE FUNCTION erp_tax_policy_{function}_insert()')
    for table, _ in NATIVE:
        op.execute(f'CREATE TRIGGER tax_policy_native_guard BEFORE INSERT OR UPDATE OR DELETE ON {table} FOR EACH ROW EXECUTE FUNCTION erp_tax_policy_native_guard()')
        op.execute(f'CREATE TRIGGER tax_policy_native_truncate BEFORE TRUNCATE ON {table} FOR EACH STATEMENT EXECUTE FUNCTION erp_tax_policy_native_truncate()')
    for table in ('payroll_sick_correction_applications', REVIEW, 'payroll_sick_payroll_revisions'):
        op.execute(f'CREATE CONSTRAINT TRIGGER tax_policy_complete AFTER INSERT ON {table} DEFERRABLE INITIALLY DEFERRED FOR EACH ROW EXECUTE FUNCTION erp_tax_policy_complete()')
    op.execute('CREATE TRIGGER tax_policy_revision_insert BEFORE INSERT ON payroll_sick_payroll_revisions FOR EACH ROW EXECUTE FUNCTION erp_tax_policy_revision_insert()')
    for table in (BINDING, 'payroll_statutory_result_lines'):
        op.execute(f'CREATE CONSTRAINT TRIGGER tax_policy_provenance AFTER INSERT ON {table} DEFERRABLE INITIALLY DEFERRED FOR EACH ROW EXECUTE FUNCTION erp_tax_policy_provenance()')
    for table in (REQUEST, REVIEW, BINDING):
        op.execute(f'REVOKE ALL ON TABLE {table} FROM PUBLIC')
        op.execute(f'REVOKE UPDATE, DELETE, TRUNCATE, REFERENCES, TRIGGER ON TABLE {table} FROM erp_user')
        op.execute(f'GRANT SELECT, INSERT ON TABLE {table} TO erp_user')
        op.execute(f'GRANT USAGE, SELECT ON SEQUENCE {table}_id_seq TO erp_user')


_FUNCTIONS = r"""
CREATE FUNCTION erp_tax_policy_canonical(j jsonb) RETURNS text LANGUAGE plpgsql IMMUTABLE STRICT AS $$
DECLARE answer text;
BEGIN
  CASE jsonb_typeof(j)
    WHEN 'object' THEN SELECT '{'||coalesce(string_agg(to_jsonb(key)::text||':'||erp_tax_policy_canonical(value), ',' ORDER BY key COLLATE "C"),'')||'}' INTO answer FROM jsonb_each(j);
    WHEN 'array' THEN SELECT '['||coalesce(string_agg(erp_tax_policy_canonical(value), ',' ORDER BY ord),'')||']' INTO answer FROM jsonb_array_elements(j) WITH ORDINALITY AS a(value,ord);
    ELSE answer := j::text;
  END CASE;
  RETURN answer;
END $$;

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

CREATE FUNCTION erp_tax_policy_request_insert() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
  PERFORM id FROM companies WHERE id=NEW.company_id FOR UPDATE;
  PERFORM erp_tax_policy_source_check(NEW,true);
  RETURN NEW;
END $$;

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

CREATE FUNCTION erp_tax_policy_native_guard() RETURNS trigger LANGUAGE plpgsql AS $$
DECLARE req payroll_tax_policy_correction_requests%ROWTYPE; rev payroll_tax_policy_correction_reviews%ROWTYPE;
  period payroll_periods%ROWTYPE; selector jsonb; change_key text; matches integer; predecessor integer[];
  day date; entry jsonb; duplicate boolean; exclusions text[]:=ARRAY['id','company_id','employee_id','correction_scope_id','created_by','created_at','updated_at'];
BEGIN
  IF TG_OP<>'INSERT' THEN
    IF OLD.correction_scope_id IS NOT NULL OR (TG_OP='UPDATE' AND NEW.correction_scope_id IS NOT NULL) THEN
      RAISE EXCEPTION 'Reviewed tax-policy versions are immutable' USING ERRCODE='23514';
    END IF;
    IF TG_OP='DELETE' THEN RETURN OLD; ELSE RETURN NEW; END IF;
  END IF;
  IF NEW.correction_scope_id IS NULL THEN RETURN NEW; END IF;
  SELECT * INTO req FROM payroll_tax_policy_correction_requests WHERE company_id=NEW.company_id AND id=NEW.correction_scope_id;
  SELECT * INTO rev FROM payroll_tax_policy_correction_reviews WHERE company_id=NEW.company_id AND request_id=req.id;
  SELECT * INTO period FROM payroll_periods WHERE company_id=NEW.company_id AND id=req.payroll_period_id;
  IF req.id IS NULL OR rev.id IS NULL OR rev.creation_xid<>txid_current() OR NEW.created_by<>rev.reviewed_by
    OR NEW.effective_to IS NULL OR NEW.effective_from<period.start_date OR NEW.effective_to>period.end_date THEN
    RAISE EXCEPTION 'Native tax-policy versions require their review transaction and bounded month' USING ERRCODE='23514';
  END IF;
  IF TG_TABLE_NAME='payroll_employee_tax_profiles' THEN
    change_key:='profiles'; selector:=jsonb_build_object('employment_contract_id',NEW.employment_contract_id);
    IF NEW.employee_id<>req.employee_id OR NOT EXISTS (SELECT 1 FROM employment_contracts ec
      WHERE ec.company_id=req.company_id AND ec.id=NEW.employment_contract_id AND ec.employee_id=req.employee_id
      AND ec.start_date<=NEW.effective_from AND (ec.end_date IS NULL OR ec.end_date>=NEW.effective_to)
      AND EXISTS (SELECT 1 FROM jsonb_array_elements(req.source_snapshot::jsonb->'calculations') x
        WHERE (x->>'employment_contract_id')::integer=ec.id)) THEN
      RAISE EXCEPTION 'Corrected profile is outside the reviewed employee month' USING ERRCODE='23514';
    END IF;
    IF (NEW.category='standard' AND NEW.tax_evidence_id IS NOT NULL)
      OR (NEW.category<>'standard' AND NOT EXISTS (SELECT 1 FROM payroll_employee_tax_evidence e
        WHERE e.company_id=req.company_id AND e.id=NEW.tax_evidence_id AND e.employee_id=req.employee_id
        AND e.verification_status='verified' AND e.verified_by IS NOT NULL AND e.verified_at IS NOT NULL
        AND e.valid_from<=NEW.effective_from AND (e.valid_to IS NULL OR e.valid_to>=NEW.effective_to)
        AND e.entitlement_type=CASE WHEN NEW.category='benefit_eligible' THEN 'benefit' ELSE 'exemption' END
        AND e.entitlement_code=CASE WHEN NEW.category='benefit_eligible' THEN NEW.benefit_code ELSE NEW.exemption_code END)) THEN
      RAISE EXCEPTION 'Corrected special profile requires applicable verified documentary evidence' USING ERRCODE='23514';
    END IF;
  ELSE
    change_key:='rules'; selector:=jsonb_build_object('component',NEW.component,'employment_kind',NEW.employment_kind,'tax_profile_category',NEW.tax_profile_category);
  END IF;
  EXECUTE format('SELECT count(*) FROM jsonb_array_elements($1) e WHERE (to_jsonb(jsonb_populate_record(NULL::%I,e))-$2)=($3-$2)',TG_TABLE_NAME)
    INTO matches USING req.payload::jsonb#>ARRAY['changes',change_key],exclusions,to_jsonb(NEW);
  IF matches<>1 THEN RAISE EXCEPTION 'Native policy must exactly match one reviewed payload change' USING ERRCODE='23514'; END IF;
  EXECUTE format('SELECT EXISTS (SELECT 1 FROM %I n WHERE n.company_id=$1 AND n.correction_scope_id=$2 AND to_jsonb(n) @> $3 AND daterange(n.effective_from,n.effective_to,''[]'') && daterange($4,$5,''[]''))',TG_TABLE_NAME)
    INTO duplicate USING NEW.company_id,NEW.correction_scope_id,selector,NEW.effective_from,NEW.effective_to;
  IF duplicate THEN RAISE EXCEPTION 'Overlapping reviewed native policy selector' USING ERRCODE='23514'; END IF;
  day:=NEW.effective_from;
  WHILE day<=NEW.effective_to LOOP
    EXECUTE format('WITH RECURSIVE chain AS (
        SELECT id,parent_scope_id,0 AS depth FROM payroll_tax_policy_correction_requests WHERE company_id=$1 AND id=$2
        UNION ALL SELECT r.id,r.parent_scope_id,c.depth+1 FROM payroll_tax_policy_correction_requests r JOIN chain c ON r.id=c.parent_scope_id AND r.company_id=$1
      ), candidates AS (SELECT n.id,coalesce(c.depth,2147483647) AS depth FROM %I n LEFT JOIN chain c ON c.id=n.correction_scope_id
        WHERE n.company_id=$1 AND (n.correction_scope_id IS NULL OR c.id IS NOT NULL) AND to_jsonb(n) @> $3
        AND n.effective_from<=$4 AND (n.effective_to IS NULL OR n.effective_to>=$4))
      SELECT array_agg(id) FROM candidates WHERE depth=(SELECT min(depth) FROM candidates)',TG_TABLE_NAME)
      INTO predecessor USING NEW.company_id,req.parent_scope_id,selector,day;
    IF coalesce(cardinality(predecessor),0)>1 OR predecessor[1] IS DISTINCT FROM NEW.supersedes_id THEN
      RAISE EXCEPTION 'Reviewed policy must supersede the exact effective predecessor for its whole window' USING ERRCODE='23514';
    END IF;
    day:=day+1;
  END LOOP;
  RETURN NEW;
END $$;

CREATE FUNCTION erp_tax_policy_native_truncate() RETURNS trigger LANGUAGE plpgsql AS $$
DECLARE used boolean;
BEGIN
  EXECUTE format('SELECT EXISTS (SELECT 1 FROM %I WHERE correction_scope_id IS NOT NULL)',TG_TABLE_NAME) INTO used;
  IF used THEN RAISE EXCEPTION 'Cannot truncate reviewed native policy history' USING ERRCODE='23514'; END IF;
  RETURN NULL;
END $$;

CREATE FUNCTION erp_tax_policy_binding_insert() RETURNS trigger LANGUAGE plpgsql AS $$
DECLARE req payroll_tax_policy_correction_requests%ROWTYPE; rev payroll_tax_policy_correction_reviews%ROWTYPE;
  app payroll_sick_correction_applications%ROWTYPE; c payroll_calculations%ROWTYPE; old payroll_calculations%ROWTYPE; old_scope integer;
BEGIN
  SELECT * INTO req FROM payroll_tax_policy_correction_requests WHERE company_id=NEW.company_id AND id=NEW.scope_id;
  SELECT * INTO rev FROM payroll_tax_policy_correction_reviews WHERE company_id=NEW.company_id AND request_id=req.id;
  SELECT * INTO app FROM payroll_sick_correction_applications WHERE company_id=NEW.company_id AND id=rev.application_id;
  SELECT * INTO c FROM payroll_calculations WHERE company_id=NEW.company_id AND id=NEW.calculation_id;
  SELECT o.* INTO old FROM payroll_corrections pc JOIN payroll_calculations o ON o.company_id=pc.company_id AND o.id=pc.original_payroll_calculation_id
    WHERE pc.company_id=NEW.company_id AND pc.replacement_payroll_calculation_id=c.id;
  SELECT scope_id INTO old_scope FROM payroll_calculation_tax_policy_bindings WHERE company_id=NEW.company_id AND calculation_id=old.id;
  IF req.id IS NULL OR rev.id IS NULL OR app.source_kind IS DISTINCT FROM 'tax_policy'
    OR c.id IS NULL OR c.history_creation_xid IS DISTINCT FROM pg_current_xact_id()
    OR c.payroll_period_id<>req.payroll_period_id OR old.id IS NULL OR c.revision<>old.revision+1
    OR (c.company_id,c.payroll_period_id,c.payroll_input_id,c.employment_contract_id,c.currency_code)
      IS DISTINCT FROM (old.company_id,old.payroll_period_id,old.payroll_input_id,old.employment_contract_id,old.currency_code)
    OR NOT EXISTS (SELECT 1 FROM employment_contracts ec WHERE ec.company_id=c.company_id AND ec.id=c.employment_contract_id AND ec.employee_id=req.employee_id) THEN
    RAISE EXCEPTION 'Tax-policy binding requires a new calculation with exact reviewed payroll lineage' USING ERRCODE='23514';
  END IF;
  IF app.payroll_calculation_ids::jsonb @> jsonb_build_array(c.id) THEN
    IF rev.creation_xid<>txid_current() OR NOT req.source_snapshot::jsonb->'calculation_ids' @> jsonb_build_array(old.id)
      OR old_scope IS DISTINCT FROM req.parent_scope_id THEN
      RAISE EXCEPTION 'Initial tax-policy binding is outside its review transaction or source membership' USING ERRCODE='23514';
    END IF;
  ELSIF old_scope IS DISTINCT FROM req.id THEN
    RAISE EXCEPTION 'Later payroll revision may only inherit its exact preceding tax-policy scope' USING ERRCODE='23514';
  END IF;
  RETURN NEW;
END $$;

CREATE FUNCTION erp_tax_policy_financial(cid integer, co integer) RETURNS jsonb LANGUAGE plpgsql AS $$
DECLARE c payroll_calculations%ROWTYPE; t payroll_statutory_results%ROWTYPE; p payroll_periods%ROWTYPE;
  pit numeric; levy numeric; usc numeric; insurer numeric:=0; sick_total numeric:=0; employer_part numeric;
  row record; lower_day date; upper_day date; employer_end date; allocated_insurer numeric;
BEGIN
  SELECT * INTO c FROM payroll_calculations WHERE company_id=co AND id=cid;
  SELECT * INTO p FROM payroll_periods WHERE company_id=co AND id=c.payroll_period_id;
  SELECT * INTO t FROM payroll_statutory_results WHERE company_id=co AND payroll_calculation_id=cid;
  SELECT coalesce(sum(amount) FILTER (WHERE component='personal_income_tax'),0),
    coalesce(sum(amount) FILTER (WHERE component='military_levy'),0),
    coalesce(sum(amount) FILTER (WHERE component='unified_social_contribution'),0)
    INTO pit,levy,usc FROM payroll_statutory_result_lines WHERE company_id=co AND payroll_statutory_result_id=t.id;
  IF c.id IS NULL OR t.id IS NULL OR t.currency_code<>c.currency_code OR t.gross_amount<>c.gross_amount
    OR t.employee_withholding_amount<>pit+levy OR t.employer_contribution_amount<>usc OR t.net_amount<>c.gross_amount-pit-levy
    OR (SELECT count(DISTINCT component) FROM payroll_statutory_result_lines WHERE company_id=co AND payroll_statutory_result_id=t.id)<>3 THEN
    RAISE EXCEPTION 'Tax-policy financial evidence requires complete reconciled statutory components' USING ERRCODE='23514';
  END IF;
  FOR row IN SELECT l.amount,l.quantity,l.currency_code AS line_currency,s.*,lr.start_date AS leave_start,lr.end_date AS leave_end,lr.status AS leave_status
      FROM payroll_calculation_lines l JOIN payroll_sick_leave_calculations s ON s.company_id=l.company_id AND s.id=l.source_sick_leave_calculation_id
      JOIN leave_requests lr ON lr.company_id=s.company_id AND lr.id=s.leave_request_id
      WHERE l.company_id=co AND l.payroll_calculation_id=cid AND l.line_type='sick_pay' LOOP
    IF row.employment_contract_id<>c.employment_contract_id OR row.leave_status<>'approved' OR row.currency_code<>'UAH' OR row.line_currency<>'UAH' THEN
      RAISE EXCEPTION 'Invalid sick funding source in tax-policy correction' USING ERRCODE='23514';
    END IF;
    sick_total:=sick_total+row.amount;
    IF row.rule_version IN ('2-2026-monthly-ceilings','3-2026-first-day-monthly') THEN
      IF jsonb_typeof(row.insurance_assessment::jsonb->'daily_allocation') IS DISTINCT FROM 'array' THEN
        RAISE EXCEPTION 'Dated sick allocation evidence is missing' USING ERRCODE='23514';
      END IF;
      SELECT coalesce(sum((d->>'amount')::numeric),0) INTO allocated_insurer FROM jsonb_array_elements(row.insurance_assessment::jsonb->'daily_allocation') d
        WHERE d->>'payer'='insurer' AND (d->>'date')::date BETWEEN p.start_date AND p.end_date;
      insurer:=insurer+allocated_insurer;
    ELSIF row.insurer_days=0 THEN NULL;
    ELSIF row.employer_days=0 THEN insurer:=insurer+row.amount;
    ELSE
      IF row.benefit_case_code<>'ORDINARY_TEMPORARY_INCAPACITY' OR row.employer_days<>trunc(row.employer_days) THEN
        RAISE EXCEPTION 'Mixed sick funding lacks an applicable dated allocation' USING ERRCODE='23514';
      END IF;
      employer_end:=row.leave_start+row.employer_days::integer-1;
      lower_day:=greatest(row.leave_start,p.start_date); upper_day:=least(employer_end,p.end_date);
      employer_part:=CASE WHEN lower_day>upper_day THEN 0 ELSE
        round(row.employer_amount*(upper_day-row.leave_start+1)/(employer_end-row.leave_start+1),2)
        -round(row.employer_amount*(lower_day-row.leave_start)/(employer_end-row.leave_start+1),2) END;
      insurer:=insurer+row.amount-employer_part;
    END IF;
  END LOOP;
  IF sick_total<>(SELECT coalesce(sum(amount),0) FROM payroll_calculation_lines WHERE company_id=co AND payroll_calculation_id=cid AND line_type='sick_pay')
    OR insurer<0 OR insurer>sick_total OR sick_total>c.gross_amount THEN
    RAISE EXCEPTION 'Sick funding does not reconcile to original earning sources' USING ERRCODE='23514';
  END IF;
  RETURN jsonb_build_object('gross',c.gross_amount,'employer_gross',c.gross_amount-insurer,'insurer_gross',insurer,
    'personal_income_tax',pit,'military_levy',levy,'employer_contribution',usc,'net',t.net_amount);
END $$;

CREATE FUNCTION erp_tax_policy_money(j jsonb) RETURNS jsonb LANGUAGE sql IMMUTABLE STRICT AS $$
  SELECT jsonb_object_agg(k,(j->>k)::numeric) FROM unnest(ARRAY['gross','employer_gross','insurer_gross','personal_income_tax','military_levy','employer_contribution','net']) AS fields(k)
$$;

CREATE FUNCTION erp_tax_policy_journal_check(jid integer, cid integer, co integer, actor integer,
  posted_on date, before_money jsonb, after_money jsonb, full_accrual boolean) RETURNS void LANGUAGE plpgsql AS $$
DECLARE j journal_entries%ROWTYPE; chart text; expense_code text; sick_code text; usc_expense_code text;
  insurance_code text; usc_code text; sick_total numeric; employer_sick numeric; expected jsonb; actual jsonb;
  dg numeric; di numeric; du numeric; dn numeric; dp numeric; dv numeric;
BEGIN
  SELECT * INTO j FROM journal_entries WHERE company_id=co AND id=jid;
  SELECT chart_of_accounts_template INTO chart FROM companies WHERE id=co;
  IF j.id IS NULL OR j.payroll_calculation_id IS DISTINCT FROM cid OR j.created_by<>actor OR j.status<>'posted'
    OR j.entry_date<>posted_on OR j.reversal_of_id IS NOT NULL OR chart NOT IN ('general_291','simplified_186') THEN
    RAISE EXCEPTION 'Tax-policy journal must be the exact posted replacement accrual' USING ERRCODE='23514';
  END IF;
  expense_code:=CASE WHEN chart='general_291' THEN '92' ELSE '90' END;
  sick_code:=CASE WHEN chart='general_291' THEN '94' ELSE '97' END;
  usc_expense_code:=CASE WHEN chart='general_291' THEN '92' ELSE '91' END;
  insurance_code:=CASE WHEN chart='general_291' THEN '378' ELSE '37' END;
  usc_code:=CASE WHEN chart='general_291' THEN '65' ELSE '64' END;
  SELECT coalesce(sum(amount),0) INTO sick_total FROM payroll_calculation_lines WHERE company_id=co AND payroll_calculation_id=cid AND line_type='sick_pay';
  employer_sick:=CASE WHEN full_accrual THEN sick_total-(after_money->>'insurer_gross')::numeric ELSE 0 END;
  dg:=(after_money->>'employer_gross')::numeric-CASE WHEN full_accrual THEN employer_sick ELSE (before_money->>'employer_gross')::numeric END;
  di:=(after_money->>'insurer_gross')::numeric-CASE WHEN full_accrual THEN 0 ELSE (before_money->>'insurer_gross')::numeric END;
  du:=(after_money->>'employer_contribution')::numeric-CASE WHEN full_accrual THEN 0 ELSE (before_money->>'employer_contribution')::numeric END;
  dn:=(after_money->>'net')::numeric-CASE WHEN full_accrual THEN 0 ELSE (before_money->>'net')::numeric END;
  dp:=(after_money->>'personal_income_tax')::numeric-CASE WHEN full_accrual THEN 0 ELSE (before_money->>'personal_income_tax')::numeric END;
  dv:=(after_money->>'military_levy')::numeric-CASE WHEN full_accrual THEN 0 ELSE (before_money->>'military_levy')::numeric END;
  WITH movements(code,amount,debit_side) AS (VALUES
    (expense_code,dg,true),(sick_code,employer_sick,true),(insurance_code,di,true),
    (usc_expense_code,du,true),('66',dn,false),('64',dp,false),('64',dv,false),(usc_code,du,false)),
  grouped AS (SELECT code,
    sum(CASE WHEN (amount>0)=debit_side THEN abs(amount) ELSE 0 END) AS debit,
    sum(CASE WHEN (amount>0)=debit_side THEN 0 ELSE abs(amount) END) AS credit
    FROM movements WHERE amount<>0 GROUP BY code)
  SELECT coalesce(jsonb_agg(jsonb_build_object('code',code,'debit',debit,'credit',credit) ORDER BY code),'[]'::jsonb) INTO expected FROM grouped;
  SELECT coalesce(jsonb_agg(jsonb_build_object('code',code,'debit',debit,'credit',credit) ORDER BY code),'[]'::jsonb) INTO actual FROM (
    SELECT a.code,sum(l.debit) AS debit,sum(l.credit) AS credit FROM journal_entry_lines l JOIN accounts a ON a.id=l.account_id
    WHERE l.journal_entry_id=j.id GROUP BY a.code) totals;
  IF actual IS DISTINCT FROM expected OR expected='[]'::jsonb OR EXISTS (
    SELECT 1 FROM journal_entry_lines l JOIN accounts a ON a.id=l.account_id WHERE l.journal_entry_id=j.id
      AND (a.company_id<>co OR NOT a.is_system OR NOT a.is_active OR NOT a.is_postable)) THEN
    RAISE EXCEPTION 'Tax-policy posted journal differs from exact signed or full accrual amounts and accounts' USING ERRCODE='23514';
  END IF;
END $$;

CREATE FUNCTION erp_tax_policy_recognized(cid integer, co integer, as_of date) RETURNS jsonb LANGUAGE plpgsql AS $$
DECLARE current_id integer:=cid; seen integer[]:='{}'; result jsonb:='[]';
  c payroll_calculations%ROWTYPE; old payroll_calculations%ROWTYPE;
  r payroll_sick_payroll_revisions%ROWTYPE; a payroll_sick_correction_applications%ROWTYPE; j journal_entries%ROWTYPE;
BEGIN
  WHILE current_id IS NOT NULL LOOP
    IF current_id=ANY(seen) THEN RAISE EXCEPTION 'Cyclic financial correction lineage' USING ERRCODE='23514'; END IF;
    seen:=array_append(seen,current_id);
    SELECT * INTO c FROM payroll_calculations WHERE company_id=co AND id=current_id;
    SELECT * INTO r FROM payroll_sick_payroll_revisions WHERE company_id=co AND replacement_calculation_id=current_id;
    SELECT * INTO j FROM journal_entries WHERE company_id=co AND payroll_calculation_id=current_id AND reversal_of_id IS NULL;
    IF c.id IS NULL THEN RAISE EXCEPTION 'Missing financial correction member' USING ERRCODE='23514'; END IF;
    IF r.id IS NOT NULL THEN
      SELECT * INTO a FROM payroll_sick_correction_applications WHERE company_id=co AND id=r.application_id;
      SELECT * INTO old FROM payroll_calculations WHERE company_id=co AND id=r.original_calculation_id;
      IF a.id IS NULL OR a.correction_date>as_of OR old.id IS NULL OR c.revision<>old.revision+1
        OR (c.payroll_period_id,c.payroll_input_id,c.employment_contract_id,c.currency_code)
          IS DISTINCT FROM (old.payroll_period_id,old.payroll_input_id,old.employment_contract_id,old.currency_code)
        OR NOT EXISTS (SELECT 1 FROM payroll_corrections pc WHERE pc.company_id=co
          AND pc.original_payroll_calculation_id=old.id AND pc.replacement_payroll_calculation_id=c.id) THEN
        RAISE EXCEPTION 'Financial correction ancestry or dates are invalid' USING ERRCODE='23514';
      END IF;
      IF erp_tax_policy_money(r.original_financial::jsonb) IS DISTINCT FROM erp_tax_policy_financial(old.id,co)
        OR erp_tax_policy_money(r.replacement_financial::jsonb) IS DISTINCT FROM erp_tax_policy_financial(c.id,co)
        OR r.net_delta IS DISTINCT FROM (r.replacement_financial->>'net')::numeric-(r.original_financial->>'net')::numeric THEN
        RAISE EXCEPTION 'Financial correction ancestry differs from actual statutory amounts' USING ERRCODE='23514';
      END IF;
      IF r.journal_entry_id IS NULL THEN
        IF j.id IS NOT NULL OR erp_tax_policy_money(r.original_financial::jsonb) IS DISTINCT FROM erp_tax_policy_money(r.replacement_financial::jsonb) OR r.net_delta<>0 THEN
          RAISE EXCEPTION 'Zero correction ancestry lacks true financial equality' USING ERRCODE='23514';
        END IF;
      ELSIF j.id IS DISTINCT FROM r.journal_entry_id OR j.status<>'posted' OR j.entry_date>as_of THEN
        RAISE EXCEPTION 'Signed correction ancestry is not posted by correction date' USING ERRCODE='23514';
      END IF;
      current_id:=old.id;
    ELSE
      IF j.id IS NULL OR j.status<>'posted' OR j.entry_date>as_of THEN
        RAISE EXCEPTION 'Recognized correction requires an original posted accrual' USING ERRCODE='23514';
      END IF;
      current_id:=NULL;
    END IF;
    IF j.id IS NOT NULL THEN result:=result||jsonb_build_array(to_jsonb(j)); END IF;
  END LOOP;
  RETURN result;
END $$;

CREATE FUNCTION erp_tax_policy_application_check(app_id integer, co integer) RETURNS void LANGUAGE plpgsql AS $$
DECLARE app payroll_sick_correction_applications%ROWTYPE; req payroll_tax_policy_correction_requests%ROWTYPE;
  review payroll_tax_policy_correction_reviews%ROWTYPE; old payroll_calculations%ROWTYPE; c payroll_calculations%ROWTYPE;
  ledger payroll_sick_payroll_revisions%ROWTYPE; item jsonb; new_ids jsonb; original_ids jsonb;
  before_money jsonb; after_money jsonb; old_lines jsonb; new_lines jsonb; jid integer; recognized jsonb;
BEGIN
  SELECT * INTO app FROM payroll_sick_correction_applications WHERE company_id=co AND id=app_id;
  IF app.source_kind IS DISTINCT FROM 'tax_policy' THEN RETURN; END IF;
  SELECT * INTO review FROM payroll_tax_policy_correction_reviews WHERE company_id=co AND application_id=app.id;
  SELECT * INTO req FROM payroll_tax_policy_correction_requests WHERE company_id=co AND id=review.request_id;
  IF req.id IS NULL OR review.id IS NULL OR review.reviewed_by=req.created_by OR app.created_by<>req.created_by
    OR app.request_fingerprint<>req.fingerprint OR review.reviewed_fingerprint<>req.fingerprint OR review.reviewed_source_sha256<>req.source_sha256 THEN
    RAISE EXCEPTION 'Tax-policy application is missing exact independent review' USING ERRCODE='23514';
  END IF;
  new_ids:=app.payroll_calculation_ids::jsonb;
  IF jsonb_typeof(new_ids) IS DISTINCT FROM 'array' OR jsonb_array_length(new_ids)=0
    OR jsonb_array_length(new_ids)<>(SELECT count(DISTINCT value::integer) FROM jsonb_array_elements_text(new_ids)) THEN
    RAISE EXCEPTION 'Tax-policy application replacement membership is empty or duplicated' USING ERRCODE='23514';
  END IF;
  SELECT jsonb_agg(pc.original_payroll_calculation_id ORDER BY pc.original_payroll_calculation_id) INTO original_ids
    FROM payroll_corrections pc WHERE pc.company_id=co AND new_ids @> jsonb_build_array(pc.replacement_payroll_calculation_id);
  IF original_ids IS DISTINCT FROM req.source_snapshot::jsonb->'calculation_ids'
    OR jsonb_array_length(new_ids)<>jsonb_array_length(original_ids)
    OR (SELECT count(*) FROM payroll_employee_tax_profiles WHERE company_id=co AND correction_scope_id=req.id)<>jsonb_array_length(req.payload::jsonb#>'{changes,profiles}')
    OR (SELECT count(*) FROM payroll_statutory_base_rules WHERE company_id=co AND correction_scope_id=req.id)<>jsonb_array_length(req.payload::jsonb#>'{changes,rules}') THEN
    RAISE EXCEPTION 'Tax-policy application omits reviewed source members or native changes' USING ERRCODE='23514';
  END IF;
  FOR item IN SELECT value FROM jsonb_array_elements(req.source_snapshot::jsonb->'calculations') LOOP
    SELECT * INTO old FROM payroll_calculations WHERE company_id=co AND id=(item->>'id')::integer;
    SELECT n.* INTO c FROM payroll_corrections pc JOIN payroll_calculations n ON n.company_id=pc.company_id AND n.id=pc.replacement_payroll_calculation_id
      WHERE pc.company_id=co AND pc.original_payroll_calculation_id=old.id AND new_ids @> jsonb_build_array(n.id);
    IF old.id IS NULL OR c.id IS NULL OR c.revision<>old.revision+1 OR c.calculated_by<>review.reviewed_by
      OR (c.company_id,c.payroll_period_id,c.payroll_input_id,c.employment_contract_id,c.currency_code,c.gross_amount)
        IS DISTINCT FROM (old.company_id,old.payroll_period_id,old.payroll_input_id,old.employment_contract_id,old.currency_code,old.gross_amount)
      OR NOT EXISTS (SELECT 1 FROM payroll_calculation_tax_policy_bindings b WHERE b.company_id=co AND b.calculation_id=c.id AND b.scope_id=req.id)
      OR NOT EXISTS (SELECT 1 FROM payroll_statutory_results s WHERE s.company_id=co AND s.payroll_calculation_id=c.id AND s.calculated_by=review.reviewed_by) THEN
      RAISE EXCEPTION 'Tax-policy replacement must preserve earning ownership and have reviewed statutory binding' USING ERRCODE='23514';
    END IF;
    SELECT jsonb_agg(to_jsonb(l)-ARRAY['id','payroll_calculation_id','created_at'] ORDER BY line_no) INTO old_lines FROM payroll_calculation_lines l WHERE company_id=co AND payroll_calculation_id=old.id;
    SELECT jsonb_agg(to_jsonb(l)-ARRAY['id','payroll_calculation_id','created_at'] ORDER BY line_no) INTO new_lines FROM payroll_calculation_lines l WHERE company_id=co AND payroll_calculation_id=c.id;
    IF old_lines IS DISTINCT FROM new_lines THEN RAISE EXCEPTION 'Tax-only correction changed immutable earning lines or source fields' USING ERRCODE='23514'; END IF;
    before_money:=erp_tax_policy_financial(old.id,co); after_money:=erp_tax_policy_financial(c.id,co);
    IF before_money IS DISTINCT FROM erp_tax_policy_money(item->'financial')
      OR before_money->'gross' IS DISTINCT FROM after_money->'gross'
      OR before_money->'employer_gross' IS DISTINCT FROM after_money->'employer_gross'
      OR before_money->'insurer_gross' IS DISTINCT FROM after_money->'insurer_gross' THEN
      RAISE EXCEPTION 'Tax-only correction changed gross funding or its reviewed financial source' USING ERRCODE='23514';
    END IF;
    SELECT * INTO ledger FROM payroll_sick_payroll_revisions WHERE company_id=co AND application_id=app.id AND replacement_calculation_id=c.id;
    SELECT id INTO jid FROM journal_entries WHERE company_id=co AND payroll_calculation_id=c.id AND reversal_of_id IS NULL;
    IF item->>'accounting_mode'='full_new_accrual' THEN
      IF item->'journal' IS DISTINCT FROM 'null'::jsonb OR ledger.id IS NOT NULL
        OR EXISTS (SELECT 1 FROM journal_entries WHERE company_id=co AND payroll_calculation_id=old.id)
        OR EXISTS (SELECT 1 FROM payroll_sick_payroll_revisions WHERE company_id=co AND replacement_calculation_id=old.id) THEN
        RAISE EXCEPTION 'Full new accrual cannot replace recognized financial history' USING ERRCODE='23514';
      END IF;
      PERFORM erp_tax_policy_journal_check(jid,c.id,co,review.reviewed_by,app.correction_date,before_money,after_money,true);
    ELSIF item->>'accounting_mode'='signed_delta' THEN
      recognized:=erp_tax_policy_recognized(old.id,co,app.correction_date);
      IF ledger.id IS NULL OR ledger.original_calculation_id<>old.id
        OR erp_tax_policy_money(ledger.original_financial::jsonb) IS DISTINCT FROM before_money
        OR erp_tax_policy_money(ledger.replacement_financial::jsonb) IS DISTINCT FROM after_money
        OR ledger.net_delta IS DISTINCT FROM (after_money->>'net')::numeric-(before_money->>'net')::numeric THEN
        RAISE EXCEPTION 'Signed tax correction requires exact persisted financial revision evidence' USING ERRCODE='23514';
      END IF;
      IF before_money=after_money THEN
        IF ledger.journal_entry_id IS NOT NULL OR jid IS NOT NULL THEN
          RAISE EXCEPTION 'True zero tax correction must not create an accrual journal' USING ERRCODE='23514';
        END IF;
      ELSE
        IF ledger.journal_entry_id IS DISTINCT FROM jid THEN RAISE EXCEPTION 'Signed tax correction journal differs from revision evidence' USING ERRCODE='23514'; END IF;
        PERFORM erp_tax_policy_journal_check(jid,c.id,co,review.reviewed_by,app.correction_date,before_money,after_money,false);
      END IF;
    ELSE RAISE EXCEPTION 'Unknown reviewed tax-policy accounting mode' USING ERRCODE='23514'; END IF;
  END LOOP;
  IF EXISTS (SELECT 1 FROM payroll_sick_payroll_revisions r WHERE r.company_id=co AND r.application_id=app.id
    AND NOT new_ids @> jsonb_build_array(r.replacement_calculation_id)) THEN
    RAISE EXCEPTION 'Tax-policy financial revision is outside the reviewed application' USING ERRCODE='23514';
  END IF;
END $$;

CREATE FUNCTION erp_tax_policy_complete() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
  IF TG_TABLE_NAME='payroll_sick_correction_applications' THEN
    PERFORM erp_tax_policy_application_check(NEW.id,NEW.company_id);
  ELSE PERFORM erp_tax_policy_application_check(NEW.application_id,NEW.company_id); END IF;
  RETURN NEW;
END $$;

CREATE FUNCTION erp_tax_policy_revision_insert() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
  IF EXISTS (SELECT 1 FROM payroll_sick_correction_applications a WHERE a.company_id=NEW.company_id AND a.id=NEW.application_id AND a.source_kind='tax_policy')
    AND NOT EXISTS (SELECT 1 FROM payroll_tax_policy_correction_reviews r WHERE r.company_id=NEW.company_id AND r.application_id=NEW.application_id AND r.creation_xid=txid_current()) THEN
    RAISE EXCEPTION 'Tax-policy financial revision must be created within its independent review transaction' USING ERRCODE='23514';
  END IF;
  RETURN NEW;
END $$;

CREATE FUNCTION erp_tax_policy_provenance() RETURNS trigger LANGUAGE plpgsql AS $$
DECLARE cid integer; scope integer; scoped integer; chain integer[]; line record;
BEGIN
  IF TG_TABLE_NAME='payroll_calculation_tax_policy_bindings' THEN cid:=NEW.calculation_id;
  ELSE SELECT payroll_calculation_id INTO cid FROM payroll_statutory_results WHERE company_id=NEW.company_id AND id=NEW.payroll_statutory_result_id; END IF;
  SELECT scope_id INTO scope FROM payroll_calculation_tax_policy_bindings WHERE company_id=NEW.company_id AND calculation_id=cid;
  WITH RECURSIVE ancestors AS (
    SELECT id,parent_scope_id FROM payroll_tax_policy_correction_requests WHERE company_id=NEW.company_id AND id=scope
    UNION ALL SELECT r.id,r.parent_scope_id FROM payroll_tax_policy_correction_requests r JOIN ancestors a ON a.parent_scope_id=r.id AND r.company_id=NEW.company_id)
    SELECT array_agg(id) INTO chain FROM ancestors;
  FOR line IN SELECT l.source_tax_profile_id,l.source_base_rule_id FROM payroll_statutory_result_lines l
    JOIN payroll_statutory_results s ON s.company_id=l.company_id AND s.id=l.payroll_statutory_result_id
    WHERE s.company_id=NEW.company_id AND s.payroll_calculation_id=cid LOOP
    SELECT correction_scope_id INTO scoped FROM payroll_employee_tax_profiles WHERE company_id=NEW.company_id AND id=line.source_tax_profile_id;
    IF scoped IS NOT NULL AND (scope IS NULL OR NOT scoped=ANY(chain)) THEN
      RAISE EXCEPTION 'Statutory profile is outside the calculation reviewed tax-policy lineage' USING ERRCODE='23514';
    END IF;
    SELECT correction_scope_id INTO scoped FROM payroll_statutory_base_rules WHERE company_id=NEW.company_id AND id=line.source_base_rule_id;
    IF scoped IS NOT NULL AND (scope IS NULL OR NOT scoped=ANY(chain)) THEN
      RAISE EXCEPTION 'Statutory base rule is outside the calculation reviewed tax-policy lineage' USING ERRCODE='23514';
    END IF;
  END LOOP;
  RETURN NEW;
END $$;
"""


def downgrade():
    op.execute('LOCK TABLE payroll_tax_policy_correction_requests, payroll_tax_policy_correction_reviews, '
        'payroll_calculation_tax_policy_bindings, payroll_employee_tax_profiles, payroll_statutory_base_rules, '
        'payroll_sick_correction_applications IN ACCESS EXCLUSIVE MODE')
    if op.get_bind().scalar(sa.text('''SELECT
        EXISTS (SELECT 1 FROM payroll_tax_policy_correction_requests)
        OR EXISTS (SELECT 1 FROM payroll_tax_policy_correction_reviews)
        OR EXISTS (SELECT 1 FROM payroll_calculation_tax_policy_bindings)
        OR EXISTS (SELECT 1 FROM payroll_employee_tax_profiles WHERE correction_scope_id IS NOT NULL)
        OR EXISTS (SELECT 1 FROM payroll_statutory_base_rules WHERE correction_scope_id IS NOT NULL)
        OR EXISTS (SELECT 1 FROM payroll_sick_correction_applications WHERE source_kind='tax_policy')''')):
        raise RuntimeError('Cannot discard pending or approved historical tax-policy correction history')
    for table in (BINDING, 'payroll_statutory_result_lines'):
        op.execute(f'DROP TRIGGER tax_policy_provenance ON {table}')
    op.execute('DROP TRIGGER tax_policy_revision_insert ON payroll_sick_payroll_revisions')
    for table in ('payroll_sick_correction_applications', REVIEW, 'payroll_sick_payroll_revisions'):
        op.execute(f'DROP TRIGGER tax_policy_complete ON {table}')
    for table, _ in NATIVE:
        op.execute(f'DROP TRIGGER tax_policy_native_guard ON {table}')
        op.execute(f'DROP TRIGGER tax_policy_native_truncate ON {table}')
    for table in (REQUEST, REVIEW, BINDING):
        op.execute(f'DROP TRIGGER tax_policy_insert ON {table}')
        op.execute(f'DROP TRIGGER tax_policy_immutable ON {table}')
        op.execute(f'DROP TRIGGER tax_policy_truncate ON {table}')
    for signature in (
        'erp_tax_policy_provenance()', 'erp_tax_policy_revision_insert()', 'erp_tax_policy_complete()',
        'erp_tax_policy_application_check(integer,integer)', 'erp_tax_policy_recognized(integer,integer,date)',
        'erp_tax_policy_journal_check(integer,integer,integer,integer,date,jsonb,jsonb,boolean)',
        'erp_tax_policy_money(jsonb)', 'erp_tax_policy_financial(integer,integer)',
        'erp_tax_policy_binding_insert()', 'erp_tax_policy_native_truncate()', 'erp_tax_policy_native_guard()',
        'erp_tax_policy_review_insert()', 'erp_tax_policy_request_insert()',
        'erp_tax_policy_source_check(payroll_tax_policy_correction_requests,boolean)', 'erp_tax_policy_canonical(jsonb)',
    ):
        op.execute('DROP FUNCTION '+signature)
    _source_kind(False)
    for table, prefix in NATIVE:
        op.drop_constraint('ck_'+prefix+'_supersedes', table, type_='check')
        op.drop_constraint('fk_'+prefix+'_supersedes', table, type_='foreignkey')
        op.drop_constraint('fk_'+prefix+'_correction_scope', table, type_='foreignkey')
        op.drop_column(table, 'supersedes_id')
        op.drop_column(table, 'correction_scope_id')
    op.drop_table(BINDING)
    op.drop_table(REVIEW)
    op.drop_table(REQUEST)

"""Independent complete employee-month minimum-wage corrections (scratch).

Native source_kind=min_wage; no historical financial/source mutation.
Prepared against Package A parent, finalized only after its accepted gate.
"""
from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision='p13minmonth261208'
down_revision='p13psprecalc261208'
branch_labels=None
depends_on=None
MODEL_SOURCE_SHA256='8234b08daa75a4a7df5290bf11151416742b59af97b01f2430b840cae1098c11'
TABLES=('payroll_minimum_wage_correction_requests', 'payroll_minimum_wage_correction_reviews')

def _tables():
    op.create_table('payroll_minimum_wage_correction_requests',
        sa.Column('id', sa.Integer, primary_key=True, nullable=False),
        sa.Column('company_id', sa.Integer(), sa.ForeignKey('companies.id'), nullable=False),
        sa.Column('employee_id', sa.Integer, nullable=False),
        sa.Column('payroll_period_id', sa.Integer, nullable=False),
        sa.Column('calculation_id', sa.Integer, nullable=False),
        sa.Column('request_key', sa.String(90), nullable=False),
        sa.Column('fingerprint', sa.String(64), nullable=False),
        sa.Column('payload', postgresql.JSONB, nullable=False),
        sa.Column('source_snapshot', postgresql.JSONB, nullable=False),
        sa.Column('source_sha256', sa.String(64), nullable=False),
        sa.Column('created_by', sa.Integer(), sa.ForeignKey('users.id'), nullable=False),
        sa.Column('created_at', sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.UniqueConstraint('company_id', 'id', name='uq_min_wage_request_company'),
        sa.UniqueConstraint('company_id', 'request_key', name='uq_min_wage_request_key'),
        sa.ForeignKeyConstraint(['company_id', 'employee_id'], ['employees.company_id', 'employees.id'], name='fk_min_wage_request_employee'),
        sa.ForeignKeyConstraint(['company_id', 'payroll_period_id'], ['payroll_periods.company_id', 'payroll_periods.id'], name='fk_min_wage_request_period'),
        sa.ForeignKeyConstraint(['company_id', 'calculation_id'], ['payroll_calculations.company_id', 'payroll_calculations.id'], name='fk_min_wage_request_calculation'),
        sa.CheckConstraint("fingerprint ~ '^[0-9a-f]{64}$' AND source_sha256 ~ '^[0-9a-f]{64}$'", name='ck_min_wage_request_hashes'),
        sa.CheckConstraint("length(trim(request_key)) > 0 AND jsonb_typeof(payload)='object' AND jsonb_typeof(source_snapshot)='object'", name='ck_min_wage_request_payload'))
    op.create_table('payroll_minimum_wage_correction_reviews',
        sa.Column('id', sa.Integer, primary_key=True, nullable=False),
        sa.Column('company_id', sa.Integer(), sa.ForeignKey('companies.id'), nullable=False),
        sa.Column('request_id', sa.Integer, nullable=False),
        sa.Column('application_id', sa.Integer, nullable=False),
        sa.Column('reviewed_fingerprint', sa.String(64), nullable=False),
        sa.Column('reviewed_source_sha256', sa.String(64), nullable=False),
        sa.Column('reviewed_by', sa.Integer(), sa.ForeignKey('users.id'), nullable=False),
        sa.Column('reviewed_at', sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column('creation_xid', sa.BigInteger, nullable=False, server_default=sa.text('txid_current()')),
        sa.UniqueConstraint('company_id', 'id', name='uq_min_wage_review_company'),
        sa.UniqueConstraint('company_id', 'request_id', name='uq_min_wage_review_request'),
        sa.UniqueConstraint('company_id', 'application_id', name='uq_min_wage_review_application'),
        sa.ForeignKeyConstraint(['company_id', 'request_id'], ['payroll_minimum_wage_correction_requests.company_id', 'payroll_minimum_wage_correction_requests.id'], name='fk_min_wage_review_request'),
        sa.ForeignKeyConstraint(['company_id', 'application_id'], ['payroll_sick_correction_applications.company_id', 'payroll_sick_correction_applications.id'], name='fk_min_wage_review_application'),
        sa.CheckConstraint("reviewed_fingerprint ~ '^[0-9a-f]{64}$' AND reviewed_source_sha256 ~ '^[0-9a-f]{64}$'", name='ck_min_wage_review_hashes'))

_FUNCTIONS = r"""
CREATE FUNCTION erp_min_wage_decode(j jsonb) RETURNS jsonb LANGUAGE plpgsql IMMUTABLE STRICT AS $$
DECLARE result jsonb;
BEGIN
  IF jsonb_typeof(j)='object' THEN
    IF j ? 'decimal' AND (SELECT count(*) FROM jsonb_object_keys(j))=1 THEN RETURN j->'decimal'; END IF;
    IF j->>'type'='date' AND j ? 'value' AND (SELECT count(*) FROM jsonb_object_keys(j))=2 THEN RETURN j->'value'; END IF;
    SELECT coalesce(jsonb_object_agg(k,erp_min_wage_decode(v)),'{}') INTO result FROM jsonb_each(j) t(k,v);
    RETURN result;
  ELSIF jsonb_typeof(j)='array' THEN
    SELECT coalesce(jsonb_agg(erp_min_wage_decode(v) ORDER BY ord),'[]') INTO result FROM jsonb_array_elements(j) WITH ORDINALITY t(v,ord);
    RETURN result;
  END IF;
  RETURN j;
END $$;

CREATE FUNCTION erp_min_wage_lines(j jsonb) RETURNS jsonb LANGUAGE sql IMMUTABLE STRICT AS $$
  SELECT coalesce(jsonb_agg(to_jsonb(jsonb_populate_record(NULL::payroll_calculation_lines,v))
    -ARRAY['id','company_id','payroll_calculation_id','created_at'] ORDER BY ord),'[]')
    FROM jsonb_array_elements(j) WITH ORDINALITY t(v,ord)
$$;

CREATE FUNCTION erp_min_wage_replay(co integer, cid integer, requested_context jsonb) RETURNS jsonb LANGUAGE plpgsql AS $$
DECLARE c payroll_calculations%ROWTYPE; p payroll_periods%ROWTYPE; basis jsonb; payload jsonb; facts jsonb; context jsonb:=jsonb_strip_nulls(requested_context);
  earnings jsonb; entry jsonb; lines jsonb; actual_lines jsonb; ordinary_lines jsonb; line payroll_calculation_lines%ROWTYPE;
  amount numeric; included numeric:=0; excluded numeric:=0; rate numeric; worked integer; norm integer; guaranteed numeric; top_up numeric; gross numeric;
  assessment jsonb; category text; category_totals jsonb:='{}'; adjusted numeric;
BEGIN
  SELECT * INTO c FROM payroll_calculations WHERE company_id=co AND id=cid;
  SELECT * INTO p FROM payroll_periods WHERE company_id=co AND id=c.payroll_period_id;
  basis:=c.minimum_wage_assessment::jsonb->'correction_basis'; payload:=basis->'payload'; facts:=payload->'facts';
  IF c.id IS NULL OR c.currency_code<>'UAH' OR p.start_date<'2026-01-01'::date OR p.end_date>'2026-12-31'::date
    OR basis->>'seal' IS DISTINCT FROM 'creation-028-v1' OR basis->>'sha256' IS DISTINCT FROM erp_psp_digest(payload)
    OR payload->>'schema' IS DISTINCT FROM 'payroll-minimum-context-basis-v1' OR facts->>'rule_version' IS DISTINCT FROM 'UA-4695-IX-2026-v1'
    OR (payload->>'company_id')::integer IS DISTINCT FROM co OR (payload->>'payroll_period_id')::integer IS DISTINCT FROM c.payroll_period_id
    OR (payload->>'payroll_input_id')::integer IS DISTINCT FROM c.payroll_input_id OR (payload->>'employment_contract_id')::integer IS DISTINCT FROM c.employment_contract_id
    OR (facts->>'period_start')::date IS DISTINCT FROM p.start_date OR (facts->>'period_end')::date IS DISTINCT FROM p.end_date
    OR jsonb_typeof(payload->'lines') IS DISTINCT FROM 'array' OR jsonb_typeof(facts->'earnings') IS DISTINCT FROM 'array'
    OR jsonb_typeof(context) IS DISTINCT FROM 'object' OR EXISTS (SELECT 1 FROM jsonb_object_keys(context) k
      WHERE k NOT IN ('full_time_norm_minutes','norm_reference','manual_adjustment_category','manual_adjustment_reference')) THEN
    RAISE EXCEPTION 'Minimum-wage replay requires exact sealed 2026 source, ownership and typed context' USING ERRCODE='23514'; END IF;
  IF (context ? 'full_time_norm_minutes') IS DISTINCT FROM (context ? 'norm_reference')
    OR (context ? 'manual_adjustment_category') IS DISTINCT FROM (context ? 'manual_adjustment_reference')
    OR (context ? 'full_time_norm_minutes' AND (jsonb_typeof(context->'full_time_norm_minutes')<>'number'
      OR (context->>'full_time_norm_minutes')::numeric<>trunc((context->>'full_time_norm_minutes')::numeric)
      OR (context->>'full_time_norm_minutes')::numeric<=0 OR coalesce(length(trim(context->>'norm_reference')),0) NOT BETWEEN 1 AND 500))
    OR (context ? 'manual_adjustment_category' AND (coalesce(length(trim(context->>'manual_adjustment_reference')),0) NOT BETWEEN 1 AND 500
      OR context->>'manual_adjustment_category' NOT IN ('ordinary_salary','production_bonus','regular_allowance','indexation','night','overtime','hazardous','travelling','holiday_bonus','jubilee_bonus','hardship','reimbursement'))) THEN
    RAISE EXCEPTION 'Corrected norm/classification requires paired documentary references and valid values' USING ERRCODE='23514'; END IF;
  lines:=erp_min_wage_decode(payload->'lines');
  SELECT coalesce(jsonb_agg(to_jsonb(l)-ARRAY['id','company_id','payroll_calculation_id','created_at'] ORDER BY l.line_no,l.id),'[]')
    INTO ordinary_lines FROM payroll_calculation_lines l WHERE l.company_id=co AND l.payroll_calculation_id=cid AND l.line_type NOT IN ('minimum_wage','severance');
  IF erp_min_wage_lines(lines) IS DISTINCT FROM ordinary_lines THEN
    RAISE EXCEPTION 'Minimum-wage replay cannot change original frozen salary or other earning sources' USING ERRCODE='23514'; END IF;
  worked:=(facts->>'ordinary_worked_minutes')::integer;
  norm:=coalesce((context->>'full_time_norm_minutes')::integer,(facts->>'default_norm_minutes')::integer);
  rate:=(facts->>'minimum_rate')::numeric;
  IF worked IS NULL OR worked<0 OR jsonb_typeof(facts->'ordinary_worked_minutes')<>'number'
    OR (facts->>'ordinary_worked_minutes')::numeric<>worked
    OR facts->>'rate_type' IS NULL OR facts->>'rate_type' NOT IN ('monthly','hourly')
    OR rate IS DISTINCT FROM (CASE WHEN facts->>'rate_type'='monthly' THEN 8647::numeric ELSE 52::numeric END)
    OR (facts->>'rate_type'='monthly' AND (norm IS NULL OR norm<=0 OR worked>norm)) THEN
    RAISE EXCEPTION 'Minimum-wage norm, ordinary time or dated statutory amount invalid' USING ERRCODE='23514'; END IF;
  FOR entry IN SELECT value FROM jsonb_array_elements(facts->'earnings') LOOP
    category:=entry->>'category'; amount:=(entry->>'amount')::numeric;
    IF category IS NULL OR category NOT IN ('ordinary_salary','production_bonus','regular_allowance','indexation','night','overtime','hazardous','travelling','holiday_bonus','jubilee_bonus','vacation_pay','sick_pay','leave_compensation','hardship','reimbursement')
      OR amount IS NULL OR amount<0 OR amount<>round(amount,2) OR amount='NaN'::numeric THEN
      RAISE EXCEPTION 'Unclassified or invalid frozen minimum-wage earning' USING ERRCODE='23514'; END IF;
    category_totals:=category_totals||jsonb_build_object(category,coalesce((category_totals->>category)::numeric,0)+amount);
  END LOOP;
  IF jsonb_typeof(facts->'has_adjustment') IS DISTINCT FROM 'boolean' THEN RAISE EXCEPTION 'Frozen adjustment classification flag missing' USING ERRCODE='23514'; END IF;
  IF (facts->>'has_adjustment')::boolean THEN
    category:=context->>'manual_adjustment_category'; adjusted:=(facts->>'adjustment')::numeric;
    IF category IS NULL OR adjusted IS NULL OR adjusted='NaN'::numeric OR adjusted<>round(adjusted,2) THEN
      RAISE EXCEPTION 'Frozen manual adjustment requires reviewed classification and cent precision' USING ERRCODE='23514'; END IF;
    category_totals:=category_totals||jsonb_build_object(category,coalesce((category_totals->>category)::numeric,0)+adjusted);
  ELSIF context ? 'manual_adjustment_category' THEN RAISE EXCEPTION 'Correction cannot invent a manual adjustment earning' USING ERRCODE='23514'; END IF;
  FOR category,entry IN SELECT t.key,t.value FROM jsonb_each(category_totals) t LOOP
    amount:=(entry#>>'{}')::numeric;
    IF amount<0 THEN RAISE EXCEPTION 'Classified adjustment exceeds frozen category earnings' USING ERRCODE='23514'; END IF;
    IF category IN ('ordinary_salary','production_bonus','regular_allowance','indexation') THEN included:=included+amount;
    ELSE excluded:=excluded+amount; END IF;
  END LOOP;
  guaranteed:=round(rate*worked/CASE WHEN facts->>'rate_type'='monthly' THEN norm ELSE 60 END,2);
  top_up:=greatest(0,guaranteed-included);
  assessment:=jsonb_build_object('status','assessed','rule_version',facts->>'rule_version',
    'source_reference','https://zakon.rada.gov.ua/laws/show/4695-IX','rate_type',facts->>'rate_type',
    'minimum_rate',facts->'minimum_rate','ordinary_worked_minutes',worked,'full_time_norm_minutes',norm,
    'guaranteed_amount',guaranteed,'included_earnings',included,'excluded_earnings',excluded,'top_up',top_up,'request',context);
  IF top_up>0 THEN lines:=lines||jsonb_build_array(jsonb_build_object('line_no',jsonb_array_length(lines)+1,'line_type','minimum_wage',
    'description','Minimum-wage top-up; UA-4695-IX-2026-v1','quantity',1,'rate',top_up,'amount',top_up,'currency_code','UAH',
    'source_effective_from',p.start_date,'source_effective_to',p.end_date)); END IF;
  FOR line IN SELECT * FROM payroll_calculation_lines WHERE company_id=co AND payroll_calculation_id=cid AND line_type='severance' ORDER BY line_no,id LOOP
    lines:=lines||jsonb_build_array((to_jsonb(line)-ARRAY['id','company_id','payroll_calculation_id','created_at'])||jsonb_build_object('line_no',jsonb_array_length(lines)+1));
  END LOOP;
  lines:=erp_min_wage_lines(lines);
  SELECT coalesce(sum((v->>'amount')::numeric),0) INTO gross FROM jsonb_array_elements(lines) v;
  assessment:=assessment||jsonb_build_object('correction_basis',(basis-'seal')||jsonb_build_object('parent_source_fingerprint',basis->'sha256'));
  RETURN jsonb_build_object('original_calculation_id',cid,'minimum_wage_context',context,'gross_amount',gross,'lines',lines,'minimum_wage_assessment',assessment);
END $$;

CREATE FUNCTION erp_min_wage_assessment(j jsonb) RETURNS jsonb LANGUAGE plpgsql IMMUTABLE STRICT AS $$
DECLARE field text;
BEGIN
  FOREACH field IN ARRAY ARRAY['guaranteed_amount','included_earnings','excluded_earnings','top_up'] LOOP
    j:=jsonb_set(j,ARRAY[field],to_jsonb((j->>field)::numeric));
  END LOOP;
  RETURN j;
END $$;

CREATE FUNCTION erp_min_wage_plan_check(req payroll_minimum_wage_correction_requests) RETURNS void LANGUAGE plpgsql AS $$
DECLARE entry jsonb; expected jsonb; old_expected jsonb; old payroll_calculations%ROWTYPE; context jsonb; actual_lines jsonb;
BEGIN
  IF jsonb_typeof(req.source_snapshot->'replacement_plan') IS DISTINCT FROM 'array'
    OR req.source_snapshot->'calculation_ids' IS DISTINCT FROM (SELECT jsonb_agg((v->>'original_calculation_id')::integer ORDER BY (v->>'original_calculation_id')::integer)
      FROM jsonb_array_elements(req.source_snapshot->'replacement_plan') v) THEN
    RAISE EXCEPTION 'Minimum-wage replacement plan must cover every original month member exactly once' USING ERRCODE='23514'; END IF;
  FOR entry IN SELECT value FROM jsonb_array_elements(req.source_snapshot->'replacement_plan') LOOP
    SELECT * INTO old FROM payroll_calculations WHERE company_id=req.company_id AND id=(entry->>'original_calculation_id')::integer;
    context:=CASE WHEN old.id=req.calculation_id THEN jsonb_strip_nulls(req.payload->'corrected_minimum_wage_context') ELSE old.minimum_wage_assessment::jsonb->'request' END;
    expected:=erp_min_wage_replay(req.company_id,old.id,context);
    IF entry->'minimum_wage_context' IS DISTINCT FROM context OR (entry->>'gross_amount')::numeric IS DISTINCT FROM (expected->>'gross_amount')::numeric
      OR erp_min_wage_lines(entry->'lines') IS DISTINCT FROM expected->'lines'
      OR erp_min_wage_assessment(entry->'minimum_wage_assessment') IS DISTINCT FROM expected->'minimum_wage_assessment' THEN
      RAISE EXCEPTION 'Reviewed minimum-wage plan differs from independent frozen-basis replay' USING ERRCODE='23514'; END IF;
    old_expected:=erp_min_wage_replay(req.company_id,old.id,old.minimum_wage_assessment::jsonb->'request');
    SELECT coalesce(jsonb_agg(to_jsonb(l)-ARRAY['id','company_id','payroll_calculation_id','created_at'] ORDER BY l.line_no,l.id),'[]')
      INTO actual_lines FROM payroll_calculation_lines l WHERE l.company_id=req.company_id AND l.payroll_calculation_id=old.id;
    IF (old_expected->>'gross_amount')::numeric IS DISTINCT FROM old.gross_amount OR old_expected->'lines' IS DISTINCT FROM actual_lines
      OR ((old_expected->'minimum_wage_assessment')-'correction_basis') IS DISTINCT FROM erp_min_wage_assessment(old.minimum_wage_assessment::jsonb-'correction_basis') THEN
      RAISE EXCEPTION 'Original payroll no longer reconciles to its sealed minimum-wage basis' USING ERRCODE='23514'; END IF;
  END LOOP;
END $$;

CREATE FUNCTION erp_min_wage_source_check(req payroll_minimum_wage_correction_requests, require_current boolean) RETURNS void LANGUAGE plpgsql AS $$
DECLARE snap jsonb:=req.source_snapshot::jsonb; item jsonb; actual_ids jsonb; ids jsonb;
  c payroll_calculations%ROWTYPE; p payroll_periods%ROWTYPE; old_scope integer; entry jsonb;
  native_table text; native_key text; actual_count integer; found_row boolean; recognized jsonb; expected_recognition jsonb;
  source_scopes integer[]; actual_native_ids jsonb;
BEGIN
  IF jsonb_typeof(req.payload::jsonb) IS DISTINCT FROM 'object' OR jsonb_typeof(snap) IS DISTINCT FROM 'object'
    OR snap->>'schema' IS DISTINCT FROM 'payroll-minimum-wage-month-source-v1'
    OR (snap->>'company_id')::integer IS DISTINCT FROM req.company_id
    OR (snap->>'employee_id')::integer IS DISTINCT FROM req.employee_id
    OR (snap->>'payroll_period_id')::integer IS DISTINCT FROM req.payroll_period_id
    OR (req.payload->>'calculation_id')::integer IS DISTINCT FROM req.calculation_id
    OR req.payload->>'request_key' IS DISTINCT FROM req.request_key
    OR encode(sha256(convert_to(erp_tax_policy_canonical(req.payload::jsonb),'UTF8')),'hex') <> req.fingerprint
    OR encode(sha256(convert_to(erp_tax_policy_canonical(snap),'UTF8')),'hex') <> req.source_sha256 THEN
    RAISE EXCEPTION 'Tax-policy source or request fingerprint mismatch' USING ERRCODE='23514';
  END IF;
  SELECT * INTO p FROM payroll_periods WHERE company_id=req.company_id AND id=req.payroll_period_id;
  IF p.id IS NULL OR p.status<>'finalized' OR (req.payload->>'correction_date') IS NULL OR (req.payload->>'evidence_date') IS NULL OR (req.payload->>'correction_date')::date < p.end_date
    OR (req.payload->>'evidence_date')::date > (req.payload->>'correction_date')::date
    OR coalesce(length(trim(req.payload->>'evidence_reference')),0) NOT BETWEEN 10 AND 1000
    OR coalesce(length(trim(req.payload->>'reason')),0) NOT BETWEEN 10 AND 2000
    OR jsonb_typeof(req.payload->'corrected_minimum_wage_context') IS DISTINCT FROM 'object' THEN
    RAISE EXCEPTION 'Minimum-wage request requires bounded month and documentary context' USING ERRCODE='23514';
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
  IF EXISTS (SELECT 1 FROM jsonb_array_elements_text(ids) member(calculation_id) WHERE NOT EXISTS (
    SELECT 1 FROM payroll_calculation_psp_bindings b WHERE b.company_id=req.company_id AND b.calculation_id=member.calculation_id::integer)) THEN
    RAISE EXCEPTION 'Minimum-wage month correction requires native PSP provenance on every original member' USING ERRCODE='23514'; END IF;
  IF jsonb_strip_nulls(req.payload->'corrected_minimum_wage_context') IS NOT DISTINCT FROM (
    SELECT minimum_wage_assessment::jsonb->'request' FROM payroll_calculations WHERE company_id=req.company_id AND id=req.calculation_id) THEN
    RAISE EXCEPTION 'Minimum-wage documentary correction must change the anchor context' USING ERRCODE='23514'; END IF;
  IF (snap->>'parent_scope_id')::integer IS NOT NULL AND NOT EXISTS (SELECT 1 FROM payroll_tax_policy_correction_requests r
    JOIN payroll_tax_policy_correction_reviews v ON v.company_id=r.company_id AND v.request_id=r.id
    WHERE r.company_id=req.company_id AND r.id=(snap->>'parent_scope_id')::integer AND r.employee_id=req.employee_id AND r.payroll_period_id=req.payroll_period_id) THEN
    RAISE EXCEPTION 'Tax-policy parent is not an approved scope of the same employee month' USING ERRCODE='23514';
  END IF;
  WITH RECURSIVE ancestors AS (
    SELECT id,parent_scope_id FROM payroll_tax_policy_correction_requests WHERE company_id=req.company_id AND id=(snap->>'parent_scope_id')::integer
    UNION ALL SELECT r.id,r.parent_scope_id FROM payroll_tax_policy_correction_requests r JOIN ancestors a ON a.parent_scope_id=r.id AND r.company_id=req.company_id)
    SELECT coalesce(array_agg(id),'{}'::integer[]) INTO source_scopes FROM ancestors;
  FOR item IN SELECT value FROM jsonb_array_elements(snap->'calculations') LOOP
    SELECT * INTO c FROM payroll_calculations WHERE company_id=req.company_id AND id=(item->>'id')::integer;
    SELECT scope_id INTO old_scope FROM payroll_calculation_tax_policy_bindings WHERE company_id=req.company_id AND calculation_id=c.id;
    IF c.id IS NULL OR c.payroll_period_id<>req.payroll_period_id OR old_scope IS DISTINCT FROM (snap->>'parent_scope_id')::integer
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
    IF erp_tax_policy_money(item->'financial') IS DISTINCT FROM erp_tax_policy_financial(c.id,c.company_id) THEN
      RAISE EXCEPTION 'Reviewed original financial amounts differ from actual native statutory sources' USING ERRCODE='23514'; END IF;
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
  IF true THEN
    IF snap->'psp_claim_context' IS DISTINCT FROM erp_psp_claim_context(req.company_id,req.employee_id,p.start_date) THEN
      RAISE EXCEPTION 'Tax source v2 requires exact current independently reviewed PSP claim context' USING ERRCODE='23514'; END IF;
    FOR item IN SELECT value FROM jsonb_array_elements(snap->'calculations') LOOP
      IF jsonb_typeof(item->'psp_binding') IS DISTINCT FROM 'object'
        OR jsonb_typeof(item->'psp_decision') IS DISTINCT FROM 'object' THEN
        RAISE EXCEPTION 'Minimum-wage source requires retained native PSP binding and decision objects' USING ERRCODE='23514'; END IF;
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
  PERFORM erp_min_wage_plan_check(req);
END $$;

CREATE FUNCTION erp_min_wage_request_insert() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
  PERFORM id FROM companies WHERE id=NEW.company_id FOR UPDATE;
  PERFORM erp_min_wage_source_check(NEW,true);
  RETURN NEW;
END $$;

CREATE FUNCTION erp_min_wage_review_insert() RETURNS trigger LANGUAGE plpgsql AS $$
DECLARE req payroll_minimum_wage_correction_requests%ROWTYPE; app payroll_sick_correction_applications%ROWTYPE;
BEGIN
  PERFORM id FROM companies WHERE id=NEW.company_id FOR UPDATE;
  NEW.creation_xid:=txid_current();
  SELECT * INTO req FROM payroll_minimum_wage_correction_requests WHERE company_id=NEW.company_id AND id=NEW.request_id;
  SELECT * INTO app FROM payroll_sick_correction_applications WHERE company_id=NEW.company_id AND id=NEW.application_id;
  IF req.id IS NULL OR app.id IS NULL OR app.source_kind<>'min_wage' OR NEW.reviewed_by=req.created_by
    OR NEW.reviewed_fingerprint IS DISTINCT FROM req.fingerprint OR NEW.reviewed_source_sha256 IS DISTINCT FROM req.source_sha256
    OR app.request_key IS DISTINCT FROM 'min-wage:'||req.id::text OR app.request_fingerprint IS DISTINCT FROM req.fingerprint
    OR app.created_by IS DISTINCT FROM req.created_by OR app.reason IS DISTINCT FROM req.payload->>'reason'
    OR app.correction_date IS DISTINCT FROM (req.payload->>'correction_date')::date OR app.source_replacements::jsonb<>'{}'::jsonb THEN
    RAISE EXCEPTION 'Minimum-wage application requires exact independent documentary/source review' USING ERRCODE='23514'; END IF;
  PERFORM erp_min_wage_source_check(req,false);
  RETURN NEW;
END $$;

CREATE FUNCTION erp_min_wage_application_check(app_id integer, co integer) RETURNS void LANGUAGE plpgsql AS $$
DECLARE app payroll_sick_correction_applications%ROWTYPE; req payroll_minimum_wage_correction_requests%ROWTYPE;
  review payroll_minimum_wage_correction_reviews%ROWTYPE; old payroll_calculations%ROWTYPE; c payroll_calculations%ROWTYPE;
  ledger payroll_sick_payroll_revisions%ROWTYPE; correction payroll_corrections%ROWTYPE; item jsonb; expected jsonb; new_ids jsonb; original_ids jsonb;
  new_lines jsonb; before_money jsonb; after_money jsonb; jid integer; recognized jsonb; old_scope integer; new_scope integer; decision_ids integer[];
  decision payroll_psp_monthly_decisions%ROWTYPE; normalized_assessment jsonb;
BEGIN
  SELECT * INTO app FROM payroll_sick_correction_applications WHERE company_id=co AND id=app_id;
  IF app.source_kind IS DISTINCT FROM 'min_wage' THEN RETURN; END IF;
  SELECT * INTO review FROM payroll_minimum_wage_correction_reviews WHERE company_id=co AND application_id=app.id;
  SELECT * INTO req FROM payroll_minimum_wage_correction_requests WHERE company_id=co AND id=review.request_id;
  IF req.id IS NULL OR review.id IS NULL OR review.reviewed_by=req.created_by OR app.created_by<>req.created_by
    OR app.request_fingerprint IS DISTINCT FROM req.fingerprint OR review.reviewed_fingerprint IS DISTINCT FROM req.fingerprint
    OR review.reviewed_source_sha256 IS DISTINCT FROM req.source_sha256 OR app.request_key IS DISTINCT FROM 'min-wage:'||req.id::text
    OR app.reason IS DISTINCT FROM req.payload->>'reason' OR app.correction_date IS DISTINCT FROM (req.payload->>'correction_date')::date
    OR app.source_replacements::jsonb<>'{}'::jsonb OR review.creation_xid<>txid_current() THEN
    RAISE EXCEPTION 'Minimum-wage application lacks its exact independent same-transaction review' USING ERRCODE='23514'; END IF;
  new_ids:=app.payroll_calculation_ids::jsonb;
  IF jsonb_typeof(new_ids) IS DISTINCT FROM 'array' OR jsonb_array_length(new_ids)=0
    OR jsonb_array_length(new_ids)<>(SELECT count(DISTINCT value::integer) FROM jsonb_array_elements_text(new_ids)) THEN
    RAISE EXCEPTION 'Minimum-wage application replacement membership is empty or duplicated' USING ERRCODE='23514'; END IF;
  SELECT jsonb_agg(pc.original_payroll_calculation_id ORDER BY pc.original_payroll_calculation_id) INTO original_ids FROM payroll_corrections pc
    WHERE pc.company_id=co AND new_ids @> jsonb_build_array(pc.replacement_payroll_calculation_id);
  IF original_ids IS DISTINCT FROM req.source_snapshot->'calculation_ids' OR jsonb_array_length(new_ids)<>jsonb_array_length(original_ids) THEN
    RAISE EXCEPTION 'Minimum-wage application must revise every original employee-month calculation exactly once' USING ERRCODE='23514'; END IF;
  FOR item IN SELECT value FROM jsonb_array_elements(req.source_snapshot->'calculations') LOOP
    SELECT * INTO old FROM payroll_calculations WHERE company_id=co AND id=(item->>'id')::integer;
    SELECT * INTO correction FROM payroll_corrections pc WHERE pc.company_id=co AND pc.original_payroll_calculation_id=old.id
      AND new_ids @> jsonb_build_array(pc.replacement_payroll_calculation_id);
    SELECT * INTO c FROM payroll_calculations WHERE company_id=co AND id=correction.replacement_payroll_calculation_id;
    SELECT value INTO expected FROM jsonb_array_elements(req.source_snapshot->'replacement_plan') WHERE (value->>'original_calculation_id')::integer=old.id;
    SELECT b.scope_id INTO old_scope FROM payroll_calculation_tax_policy_bindings b WHERE b.company_id=co AND b.calculation_id=old.id;
    SELECT b.scope_id INTO new_scope FROM payroll_calculation_tax_policy_bindings b WHERE b.company_id=co AND b.calculation_id=c.id;
    IF c.id IS NULL OR expected IS NULL OR c.revision<>old.revision+1 OR c.calculated_by<>review.reviewed_by
      OR c.history_creation_xid::text IS DISTINCT FROM pg_current_xact_id()::text
      OR (c.company_id,c.payroll_period_id,c.payroll_input_id,c.employment_contract_id,c.currency_code)
        IS DISTINCT FROM (old.company_id,old.payroll_period_id,old.payroll_input_id,old.employment_contract_id,old.currency_code)
      OR c.gross_amount IS DISTINCT FROM (expected->>'gross_amount')::numeric OR old_scope IS DISTINCT FROM new_scope
      OR correction.request_key IS DISTINCT FROM 'min-wage:'||req.id::text||':'||old.id::text
      OR correction.created_by IS DISTINCT FROM review.reviewed_by OR correction.reason IS DISTINCT FROM app.reason
      OR NOT EXISTS (SELECT 1 FROM payroll_statutory_results s WHERE s.company_id=co AND s.payroll_calculation_id=c.id AND s.calculated_by=review.reviewed_by) THEN
      RAISE EXCEPTION 'Minimum-wage successor changed native ownership, lineage, actor, tax scope or reviewed gross' USING ERRCODE='23514'; END IF;
    SELECT coalesce(jsonb_agg(to_jsonb(l)-ARRAY['id','company_id','payroll_calculation_id','created_at'] ORDER BY l.line_no,l.id),'[]')
      INTO new_lines FROM payroll_calculation_lines l WHERE l.company_id=co AND l.payroll_calculation_id=c.id;
    normalized_assessment:=jsonb_set(c.minimum_wage_assessment::jsonb,ARRAY['correction_basis'],(c.minimum_wage_assessment::jsonb->'correction_basis')-'seal');
    IF new_lines IS DISTINCT FROM erp_min_wage_lines(expected->'lines')
      OR c.minimum_wage_assessment::jsonb#>>'{correction_basis,seal}' IS DISTINCT FROM 'creation-028-v1'
      OR normalized_assessment IS DISTINCT FROM expected->'minimum_wage_assessment' THEN
      RAISE EXCEPTION 'Persisted minimum-wage successor differs from the exact reviewed replay and sealed source' USING ERRCODE='23514'; END IF;
    before_money:=erp_tax_policy_financial(old.id,co); after_money:=erp_tax_policy_financial(c.id,co);
    IF before_money IS DISTINCT FROM erp_tax_policy_money(item->'financial')
      OR before_money->'insurer_gross' IS DISTINCT FROM after_money->'insurer_gross' THEN
      RAISE EXCEPTION 'Minimum-wage correction changed its reviewed source financial amounts or insurer-funded earnings' USING ERRCODE='23514'; END IF;
    SELECT * INTO ledger FROM payroll_sick_payroll_revisions WHERE company_id=co AND application_id=app.id AND replacement_calculation_id=c.id;
    SELECT id INTO jid FROM journal_entries WHERE company_id=co AND payroll_calculation_id=c.id AND reversal_of_id IS NULL;
    IF item->>'accounting_mode'='full_new_accrual' THEN
      IF item->'journal' IS DISTINCT FROM 'null'::jsonb OR ledger.id IS NOT NULL
        OR EXISTS (SELECT 1 FROM journal_entries WHERE company_id=co AND payroll_calculation_id=old.id)
        OR EXISTS (SELECT 1 FROM payroll_sick_payroll_revisions WHERE company_id=co AND replacement_calculation_id=old.id) THEN
        RAISE EXCEPTION 'Full minimum-wage accrual cannot disguise recognized predecessor history' USING ERRCODE='23514'; END IF;
      PERFORM erp_tax_policy_journal_check(jid,c.id,co,review.reviewed_by,app.correction_date,before_money,after_money,true);
    ELSIF item->>'accounting_mode'='signed_delta' THEN
      recognized:=erp_tax_policy_recognized(old.id,co,app.correction_date);
      IF ledger.id IS NULL OR ledger.original_calculation_id<>old.id
        OR erp_tax_policy_money(ledger.original_financial::jsonb) IS DISTINCT FROM before_money
        OR erp_tax_policy_money(ledger.replacement_financial::jsonb) IS DISTINCT FROM after_money
        OR ledger.net_delta IS DISTINCT FROM (after_money->>'net')::numeric-(before_money->>'net')::numeric THEN
        RAISE EXCEPTION 'Signed minimum-wage correction requires exact persisted financial carry-forward' USING ERRCODE='23514'; END IF;
      IF before_money=after_money THEN
        IF ledger.journal_entry_id IS NOT NULL OR jid IS NOT NULL THEN RAISE EXCEPTION 'True zero minimum-wage correction must not create an accrual journal' USING ERRCODE='23514'; END IF;
      ELSE
        IF ledger.journal_entry_id IS DISTINCT FROM jid THEN RAISE EXCEPTION 'Minimum-wage signed journal differs from revision evidence' USING ERRCODE='23514'; END IF;
        PERFORM erp_tax_policy_journal_check(jid,c.id,co,review.reviewed_by,app.correction_date,before_money,after_money,false);
      END IF;
    ELSE RAISE EXCEPTION 'Unknown minimum-wage accounting mode' USING ERRCODE='23514'; END IF;
  END LOOP;
  IF EXISTS (SELECT 1 FROM payroll_sick_payroll_revisions r WHERE r.company_id=co AND r.application_id=app.id
    AND NOT new_ids @> jsonb_build_array(r.replacement_calculation_id)) THEN
    RAISE EXCEPTION 'Financial revision lies outside reviewed minimum-wage month' USING ERRCODE='23514'; END IF;
  SELECT array_agg(DISTINCT b.decision_id) INTO decision_ids FROM payroll_calculation_psp_bindings b WHERE b.company_id=co AND new_ids @> jsonb_build_array(b.calculation_id);
  IF coalesce(array_length(decision_ids,1),0)<>1 OR jsonb_array_length(new_ids)<>(SELECT count(*) FROM payroll_calculation_psp_bindings b WHERE b.company_id=co AND new_ids @> jsonb_build_array(b.calculation_id)) THEN
    RAISE EXCEPTION 'Minimum-wage application requires one complete native PSP decision for all successors' USING ERRCODE='23514'; END IF;
  SELECT * INTO decision FROM payroll_psp_monthly_decisions WHERE company_id=co AND id=decision_ids[1];
  IF decision.source_snapshot->'claim' IS DISTINCT FROM req.source_snapshot->'psp_claim_context'
    OR decision.source_snapshot->'claim_selection' IS DISTINCT FROM jsonb_build_object('mode','reviewed_min_wage',
      'minimum_wage_request_id',req.id,'minimum_wage_review_id',review.id,'reviewed_source_sha256',req.source_sha256) THEN
    RAISE EXCEPTION 'Minimum-wage PSP decision must use the exact independently reviewed current claim facts' USING ERRCODE='23514'; END IF;
END $$;

CREATE FUNCTION erp_min_wage_complete() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
  IF TG_TABLE_NAME='payroll_sick_correction_applications' THEN PERFORM erp_min_wage_application_check(NEW.id,NEW.company_id);
  ELSE PERFORM erp_min_wage_application_check(NEW.application_id,NEW.company_id); END IF;
  RETURN NULL;
END $$;

CREATE FUNCTION erp_min_wage_revision_insert() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
  IF EXISTS (SELECT 1 FROM payroll_sick_correction_applications a WHERE a.company_id=NEW.company_id AND a.id=NEW.application_id AND a.source_kind='min_wage')
    AND NOT EXISTS (SELECT 1 FROM payroll_minimum_wage_correction_reviews r WHERE r.company_id=NEW.company_id AND r.application_id=NEW.application_id AND r.creation_xid=txid_current()) THEN
    RAISE EXCEPTION 'Minimum-wage financial revision must be created with its independent review' USING ERRCODE='23514'; END IF;
  RETURN NEW;
END $$;

CREATE FUNCTION erp_min_wage_psp_selection(co integer, emp integer, period_id integer, ids jsonb, context jsonb, selection jsonb) RETURNS void LANGUAGE plpgsql AS $$
DECLARE req payroll_minimum_wage_correction_requests%ROWTYPE; review payroll_minimum_wage_correction_reviews%ROWTYPE; app payroll_sick_correction_applications%ROWTYPE;
BEGIN
  SELECT * INTO req FROM payroll_minimum_wage_correction_requests WHERE company_id=co AND id=(selection->>'minimum_wage_request_id')::integer;
  SELECT * INTO review FROM payroll_minimum_wage_correction_reviews WHERE company_id=co AND id=(selection->>'minimum_wage_review_id')::integer;
  SELECT * INTO app FROM payroll_sick_correction_applications WHERE company_id=co AND id=review.application_id;
  IF req.id IS NULL OR review.id IS NULL OR app.id IS NULL OR review.request_id<>req.id OR review.reviewed_by=req.created_by
    OR req.employee_id<>emp OR req.payroll_period_id<>period_id OR app.source_kind<>'min_wage' OR app.created_by<>req.created_by
    OR review.reviewed_fingerprint IS DISTINCT FROM req.fingerprint OR review.reviewed_source_sha256 IS DISTINCT FROM req.source_sha256
    OR selection->>'reviewed_source_sha256' IS DISTINCT FROM req.source_sha256 OR req.source_snapshot->'psp_claim_context' IS DISTINCT FROM context
    OR app.request_fingerprint IS DISTINCT FROM req.fingerprint OR erp_psp_digest(req.payload)<>req.fingerprint OR erp_psp_digest(req.source_snapshot)<>req.source_sha256
    OR review.creation_xid<>txid_current()
    OR ids IS DISTINCT FROM (SELECT jsonb_agg(value::integer ORDER BY value::integer) FROM jsonb_array_elements_text(app.payroll_calculation_ids::jsonb))
    OR req.source_snapshot->'calculation_ids' IS DISTINCT FROM (SELECT jsonb_agg(pc.original_payroll_calculation_id ORDER BY pc.original_payroll_calculation_id) FROM payroll_corrections pc WHERE pc.company_id=co AND ids @> jsonb_build_array(pc.replacement_payroll_calculation_id)) THEN
    RAISE EXCEPTION 'PSP minimum-wage selection requires exact native independent review, source and all-peer ancestry' USING ERRCODE='23514'; END IF;
END $$;

CREATE FUNCTION erp_min_wage_immutable() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
  RAISE EXCEPTION 'Minimum-wage documentary request and independent review are immutable' USING ERRCODE='23514';
END $$;
"""

PSP_DECISION_PARENT_SHA256='94cd2942805da4011e3dcbf277fb9c97318bbfdf818d60a20cc229bddccdf7be'

_PSP_DECISION_PREVIOUS = 'CREATE OR REPLACE FUNCTION erp_psp_decision_insert() RETURNS trigger LANGUAGE plpgsql AS $$\nDECLARE context jsonb; actual_entitlement jsonb; facts jsonb; wage numeric; income_ids jsonb; selection jsonb; req payroll_tax_policy_correction_requests%ROWTYPE;\nBEGIN\n  PERFORM id FROM companies WHERE id=NEW.company_id FOR UPDATE;\n  NEW.creation_xid:=txid_current();\n  IF NEW.normative_version<>\'ua-pcu169-2026-retained-20261128-v1\'\n    OR NEW.normative_manifest_sha256<>\'93eb422cd0eeb3fe3ed07d3f0040bfff73bf64fb5b2f8b6c6297a2f6dab3dd4c\'\n    OR NEW.decision->>\'schema\' IS DISTINCT FROM \'payroll-psp-decision-v1\'\n    OR NEW.decision->>\'normative_manifest_sha256\' IS DISTINCT FROM NEW.normative_manifest_sha256\n    OR NEW.decision_sha256 IS DISTINCT FROM erp_psp_digest(NEW.decision) THEN\n    RAISE EXCEPTION \'PSP decision must bind the exact supported candidate provenance\' USING ERRCODE=\'23514\'; END IF;\n  PERFORM erp_psp_month_source(NEW,true);\n  IF EXISTS (SELECT 1 FROM payroll_statutory_results s WHERE s.company_id=NEW.company_id AND NEW.source_snapshot->\'calculation_ids\' @> jsonb_build_array(s.payroll_calculation_id))\n    OR EXISTS (SELECT 1 FROM payroll_calculation_psp_bindings b WHERE b.company_id=NEW.company_id AND NEW.source_snapshot->\'calculation_ids\' @> jsonb_build_array(b.calculation_id)) THEN\n    RAISE EXCEPTION \'PSP decision requires an entirely unbound employee-month before statutory results\' USING ERRCODE=\'23514\'; END IF;\n  context:=erp_psp_claim_context(NEW.company_id,NEW.employee_id,NEW.income_month);\n  IF NEW.source_snapshot->\'claim\' IS DISTINCT FROM context THEN RAISE EXCEPTION \'PSP claim context differs from exact current native documentary lineage\' USING ERRCODE=\'23514\'; END IF;\n  selection:=NEW.source_snapshot->\'claim_selection\';\n  IF selection->>\'mode\'=\'reviewed_tax_policy\' THEN\n    SELECT * INTO req FROM payroll_tax_policy_correction_requests WHERE company_id=NEW.company_id AND id=(selection->>\'tax_policy_request_id\')::integer;\n    IF req.id IS NULL OR req.employee_id<>NEW.employee_id OR req.payroll_period_id<>NEW.payroll_period_id\n      OR req.source_snapshot->>\'schema\'<>\'payroll-tax-policy-source-v2\' OR req.source_snapshot::jsonb->\'psp_claim_context\' IS DISTINCT FROM context\n      OR EXISTS (SELECT 1 FROM jsonb_array_elements_text(NEW.source_snapshot->\'calculation_ids\') member(calculation_id) WHERE NOT EXISTS (\n        SELECT 1 FROM payroll_calculation_tax_policy_bindings b WHERE b.company_id=NEW.company_id AND b.calculation_id=member.calculation_id::integer AND b.scope_id=req.id)) THEN\n      RAISE EXCEPTION \'PSP reviewed correction must use its exact v2 claim context and all native scope bindings\' USING ERRCODE=\'23514\'; END IF;\n  ELSIF selection->>\'mode\' IS DISTINCT FROM \'latest_as_of_month\' THEN RAISE EXCEPTION \'Unknown native PSP claim selection mode\' USING ERRCODE=\'23514\'; END IF;\n  SELECT coalesce(sum((i->>\'amount\')::numeric),0),coalesce(jsonb_agg(i->>\'payroll_calculation_line_id\' ORDER BY i->>\'payroll_calculation_line_id\' COLLATE "C"),\'[]\')\n    INTO wage,income_ids FROM jsonb_array_elements(NEW.source_snapshot->\'incomes\') i WHERE i->>\'classification\' IN (\'salary\',\'sick\',\'leave\');\n  IF NEW.decision->>\'mode\'=\'LEGACY_FROZEN_REPLAY\' THEN\n    IF context->>\'entitlement_claim_id\' IS NOT NULL OR jsonb_array_length(context->\'lifecycle_events\')<>0 THEN\n      RAISE EXCEPTION \'Known authoritative PSP facts cannot be bypassed through legacy replay\' USING ERRCODE=\'23514\'; END IF;\n    PERFORM erp_psp_legacy_check(NEW,wage,income_ids);\n  ELSE\n    IF NEW.source_snapshot->\'legacy\' IS DISTINCT FROM \'null\'::jsonb THEN RAISE EXCEPTION \'Authoritative or no-claim decision cannot carry a legacy bypass\' USING ERRCODE=\'23514\'; END IF;\n    facts:=erp_psp_context_facts(context); actual_entitlement:=erp_psp_entitlement(NEW.company_id,NEW.employee_id,facts,NEW.income_month,wage,income_ids);\n    IF erp_psp_numeric_entitlement(NEW.decision->\'entitlement\') IS DISTINCT FROM actual_entitlement\n      OR (NEW.decision->>\'mode\'=\'NO_CLAIM\' AND facts IS NOT NULL)\n      OR (NEW.decision->>\'mode\'=\'AUTHORITATIVE_CLAIM\' AND (facts IS NULL OR (actual_entitlement->>\'applied\')::numeric<=0))\n      OR (NEW.decision->>\'mode\'=\'INELIGIBLE\' AND (facts IS NULL OR (actual_entitlement->>\'applied\')::numeric<>0))\n      OR NEW.decision->>\'mode\' NOT IN (\'NO_CLAIM\',\'AUTHORITATIVE_CLAIM\',\'INELIGIBLE\') THEN\n      RAISE EXCEPTION \'PSP entitlement differs from independently recomputed native category, documents, events and wage\' USING ERRCODE=\'23514\'; END IF;\n  END IF;\n  PERFORM erp_psp_allocations_check(NEW);\n  RETURN NEW;\nEND $$;'

_PSP_DECISION_MIN_WAGE = 'CREATE OR REPLACE FUNCTION erp_psp_decision_insert() RETURNS trigger LANGUAGE plpgsql AS $$\nDECLARE context jsonb; actual_entitlement jsonb; facts jsonb; wage numeric; income_ids jsonb; selection jsonb; req payroll_tax_policy_correction_requests%ROWTYPE;\nBEGIN\n  PERFORM id FROM companies WHERE id=NEW.company_id FOR UPDATE;\n  NEW.creation_xid:=txid_current();\n  IF NEW.normative_version<>\'ua-pcu169-2026-retained-20261128-v1\'\n    OR NEW.normative_manifest_sha256<>\'93eb422cd0eeb3fe3ed07d3f0040bfff73bf64fb5b2f8b6c6297a2f6dab3dd4c\'\n    OR NEW.decision->>\'schema\' IS DISTINCT FROM \'payroll-psp-decision-v1\'\n    OR NEW.decision->>\'normative_manifest_sha256\' IS DISTINCT FROM NEW.normative_manifest_sha256\n    OR NEW.decision_sha256 IS DISTINCT FROM erp_psp_digest(NEW.decision) THEN\n    RAISE EXCEPTION \'PSP decision must bind the exact supported candidate provenance\' USING ERRCODE=\'23514\'; END IF;\n  PERFORM erp_psp_month_source(NEW,true);\n  IF EXISTS (SELECT 1 FROM payroll_statutory_results s WHERE s.company_id=NEW.company_id AND NEW.source_snapshot->\'calculation_ids\' @> jsonb_build_array(s.payroll_calculation_id))\n    OR EXISTS (SELECT 1 FROM payroll_calculation_psp_bindings b WHERE b.company_id=NEW.company_id AND NEW.source_snapshot->\'calculation_ids\' @> jsonb_build_array(b.calculation_id)) THEN\n    RAISE EXCEPTION \'PSP decision requires an entirely unbound employee-month before statutory results\' USING ERRCODE=\'23514\'; END IF;\n  context:=erp_psp_claim_context(NEW.company_id,NEW.employee_id,NEW.income_month);\n  IF NEW.source_snapshot->\'claim\' IS DISTINCT FROM context THEN RAISE EXCEPTION \'PSP claim context differs from exact current native documentary lineage\' USING ERRCODE=\'23514\'; END IF;\n  selection:=NEW.source_snapshot->\'claim_selection\';\n  IF selection->>\'mode\'=\'reviewed_tax_policy\' THEN\n    SELECT * INTO req FROM payroll_tax_policy_correction_requests WHERE company_id=NEW.company_id AND id=(selection->>\'tax_policy_request_id\')::integer;\n    IF req.id IS NULL OR req.employee_id<>NEW.employee_id OR req.payroll_period_id<>NEW.payroll_period_id\n      OR req.source_snapshot->>\'schema\'<>\'payroll-tax-policy-source-v2\' OR req.source_snapshot::jsonb->\'psp_claim_context\' IS DISTINCT FROM context\n      OR EXISTS (SELECT 1 FROM jsonb_array_elements_text(NEW.source_snapshot->\'calculation_ids\') member(calculation_id) WHERE NOT EXISTS (\n        SELECT 1 FROM payroll_calculation_tax_policy_bindings b WHERE b.company_id=NEW.company_id AND b.calculation_id=member.calculation_id::integer AND b.scope_id=req.id)) THEN\n      RAISE EXCEPTION \'PSP reviewed correction must use its exact v2 claim context and all native scope bindings\' USING ERRCODE=\'23514\'; END IF;\n  ELSIF selection->>\'mode\'=\'reviewed_min_wage\' THEN\n    PERFORM erp_min_wage_psp_selection(NEW.company_id,NEW.employee_id,NEW.payroll_period_id,\n      NEW.source_snapshot->\'calculation_ids\',context,selection);\n  ELSIF selection->>\'mode\' IS DISTINCT FROM \'latest_as_of_month\' THEN RAISE EXCEPTION \'Unknown native PSP claim selection mode\' USING ERRCODE=\'23514\'; END IF;\n  SELECT coalesce(sum((i->>\'amount\')::numeric),0),coalesce(jsonb_agg(i->>\'payroll_calculation_line_id\' ORDER BY i->>\'payroll_calculation_line_id\' COLLATE "C"),\'[]\')\n    INTO wage,income_ids FROM jsonb_array_elements(NEW.source_snapshot->\'incomes\') i WHERE i->>\'classification\' IN (\'salary\',\'sick\',\'leave\');\n  IF NEW.decision->>\'mode\'=\'LEGACY_FROZEN_REPLAY\' THEN\n    IF context->>\'entitlement_claim_id\' IS NOT NULL OR jsonb_array_length(context->\'lifecycle_events\')<>0 THEN\n      RAISE EXCEPTION \'Known authoritative PSP facts cannot be bypassed through legacy replay\' USING ERRCODE=\'23514\'; END IF;\n    PERFORM erp_psp_legacy_check(NEW,wage,income_ids);\n  ELSE\n    IF NEW.source_snapshot->\'legacy\' IS DISTINCT FROM \'null\'::jsonb THEN RAISE EXCEPTION \'Authoritative or no-claim decision cannot carry a legacy bypass\' USING ERRCODE=\'23514\'; END IF;\n    facts:=erp_psp_context_facts(context); actual_entitlement:=erp_psp_entitlement(NEW.company_id,NEW.employee_id,facts,NEW.income_month,wage,income_ids);\n    IF erp_psp_numeric_entitlement(NEW.decision->\'entitlement\') IS DISTINCT FROM actual_entitlement\n      OR (NEW.decision->>\'mode\'=\'NO_CLAIM\' AND facts IS NOT NULL)\n      OR (NEW.decision->>\'mode\'=\'AUTHORITATIVE_CLAIM\' AND (facts IS NULL OR (actual_entitlement->>\'applied\')::numeric<=0))\n      OR (NEW.decision->>\'mode\'=\'INELIGIBLE\' AND (facts IS NULL OR (actual_entitlement->>\'applied\')::numeric<>0))\n      OR NEW.decision->>\'mode\' NOT IN (\'NO_CLAIM\',\'AUTHORITATIVE_CLAIM\',\'INELIGIBLE\') THEN\n      RAISE EXCEPTION \'PSP entitlement differs from independently recomputed native category, documents, events and wage\' USING ERRCODE=\'23514\'; END IF;\n  END IF;\n  PERFORM erp_psp_allocations_check(NEW);\n  RETURN NEW;\nEND $$;'


def _source_kind(include_minimum):
    kinds = "'leave','attendance','severance','tax_policy'" + (",'min_wage'" if include_minimum else '')
    op.drop_constraint('ck_payroll_correction_source_kind', 'payroll_sick_correction_applications', type_='check')
    op.create_check_constraint('ck_payroll_correction_source_kind', 'payroll_sick_correction_applications',
        "(source_kind='sick' AND original_sick_id IS NOT NULL AND replacement_sick_id IS NOT NULL) "
        f"OR (source_kind IN ({kinds}) AND original_sick_id IS NULL AND replacement_sick_id IS NULL)")


def _function_statements():
    # Each call is one PostgreSQL statement, including the complete dollar-quoted body.
    return [part.strip() + '$$;' for part in _FUNCTIONS.strip().split('$$;') if part.strip()]


def upgrade():
    _tables()
    _source_kind(True)
    for statement in _function_statements():
        op.execute(statement)
    op.execute(_PSP_DECISION_MIN_WAGE)
    for table, kind in zip(TABLES, ('request', 'review')):
        op.execute(f'CREATE TRIGGER trg_min_wage_{kind}_insert BEFORE INSERT ON {table} FOR EACH ROW EXECUTE FUNCTION erp_min_wage_{kind}_insert()')
        op.execute(f'CREATE TRIGGER trg_min_wage_{kind}_immutable BEFORE UPDATE OR DELETE ON {table} FOR EACH ROW EXECUTE FUNCTION erp_min_wage_immutable()')
        op.execute(f'CREATE TRIGGER trg_min_wage_{kind}_truncate BEFORE TRUNCATE ON {table} FOR EACH STATEMENT EXECUTE FUNCTION erp_min_wage_immutable()')
    for table, kind in (
        ('payroll_sick_correction_applications','application'),
        ('payroll_minimum_wage_correction_reviews','review'),
        ('payroll_sick_payroll_revisions','revision')):
        op.execute(f'CREATE CONSTRAINT TRIGGER trg_min_wage_{kind}_complete AFTER INSERT ON {table} DEFERRABLE INITIALLY DEFERRED FOR EACH ROW EXECUTE FUNCTION erp_min_wage_complete()')
    op.execute('CREATE TRIGGER trg_min_wage_revision_insert BEFORE INSERT ON payroll_sick_payroll_revisions FOR EACH ROW EXECUTE FUNCTION erp_min_wage_revision_insert()')
    for table in TABLES:
        op.execute(f'REVOKE ALL ON TABLE {table} FROM PUBLIC')
        op.execute(f'REVOKE UPDATE, DELETE, TRUNCATE, REFERENCES, TRIGGER ON TABLE {table} FROM erp_user')
        op.execute(f'GRANT SELECT, INSERT ON TABLE {table} TO erp_user')
        op.execute(f'GRANT USAGE, SELECT ON SEQUENCE {table}_id_seq TO erp_user')


def downgrade():
    op.execute("LOCK TABLE payroll_minimum_wage_correction_requests, payroll_minimum_wage_correction_reviews, payroll_sick_correction_applications, payroll_sick_payroll_revisions IN ACCESS EXCLUSIVE MODE")
    op.execute("""DO $$ BEGIN
      IF EXISTS (SELECT 1 FROM payroll_minimum_wage_correction_requests)
        OR EXISTS (SELECT 1 FROM payroll_minimum_wage_correction_reviews)
        OR EXISTS (SELECT 1 FROM payroll_sick_correction_applications WHERE source_kind='min_wage') THEN
        RAISE EXCEPTION 'Cannot remove minimum-wage correction audit history' USING ERRCODE='23514';
      END IF;
    END $$""")
    for table, kind in (
        ('payroll_sick_correction_applications','application'),
        ('payroll_minimum_wage_correction_reviews','review'),
        ('payroll_sick_payroll_revisions','revision')):
        op.execute(f'DROP TRIGGER trg_min_wage_{kind}_complete ON {table}')
    op.execute('DROP TRIGGER trg_min_wage_revision_insert ON payroll_sick_payroll_revisions')
    for table, kind in zip(TABLES, ('request', 'review')):
        for suffix in ('insert','immutable','truncate'):
            op.execute(f'DROP TRIGGER trg_min_wage_{kind}_{suffix} ON {table}')
    op.execute(_PSP_DECISION_PREVIOUS)
    for signature in (
        'erp_min_wage_immutable()',
        'erp_min_wage_psp_selection(integer,integer,integer,jsonb,jsonb,jsonb)',
        'erp_min_wage_revision_insert()', 'erp_min_wage_complete()',
        'erp_min_wage_application_check(integer,integer)', 'erp_min_wage_review_insert()',
        'erp_min_wage_request_insert()',
        'erp_min_wage_source_check(payroll_minimum_wage_correction_requests,boolean)',
        'erp_min_wage_plan_check(payroll_minimum_wage_correction_requests)',
        'erp_min_wage_assessment(jsonb)', 'erp_min_wage_replay(integer,integer,jsonb)',
        'erp_min_wage_lines(jsonb)', 'erp_min_wage_decode(jsonb)'):
        op.execute('DROP FUNCTION '+signature)
    for table in reversed(TABLES):
        op.drop_table(table)
    _source_kind(False)

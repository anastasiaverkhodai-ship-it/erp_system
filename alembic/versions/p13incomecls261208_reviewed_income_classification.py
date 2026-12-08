"""Reviewed signed ordinary-salary classification, preserving date-only history."""
from alembic import op
import sqlalchemy as sa
revision='p13incomecls261208'
down_revision='p13minmonth261208'
branch_labels=None
depends_on=None
_PARENT_FUNCTION_FILE_SHA256='0bf81e99d968e7afa7633a6d537e2111af41dfe36fb68d59cfa1eb501377f6f9'
_TABLES=(
r"""
CREATE TABLE payroll_income_classification_requests (
	id SERIAL NOT NULL,
	company_id INTEGER NOT NULL,
	employee_id INTEGER NOT NULL,
	payroll_period_id INTEGER NOT NULL,
	line_id INTEGER NOT NULL,
	request_key VARCHAR(90) NOT NULL,
	fingerprint VARCHAR(64) NOT NULL,
	payload JSON NOT NULL,
	source_snapshot JSON NOT NULL,
	source_sha256 VARCHAR(64) NOT NULL,
	created_by INTEGER NOT NULL,
	created_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL,
	PRIMARY KEY (id),
	CONSTRAINT uq_pic_request_company UNIQUE (company_id, id),
	CONSTRAINT uq_pic_request_key UNIQUE (company_id, request_key),
	CONSTRAINT fk_pic_request_line FOREIGN KEY(company_id, line_id) REFERENCES payroll_calculation_lines (company_id, id),
	CONSTRAINT fk_pic_request_employee FOREIGN KEY(company_id, employee_id) REFERENCES employees (company_id, id),
	CONSTRAINT fk_pic_request_period FOREIGN KEY(company_id, payroll_period_id) REFERENCES payroll_periods (company_id, id),
	FOREIGN KEY(company_id) REFERENCES companies (id),
	FOREIGN KEY(created_by) REFERENCES users (id)
)

""",
r"""
CREATE TABLE payroll_income_classification_reviews (
	id SERIAL NOT NULL,
	company_id INTEGER NOT NULL,
	request_id INTEGER NOT NULL,
	line_id INTEGER NOT NULL,
	reviewed_by INTEGER NOT NULL,
	reviewed_fingerprint VARCHAR(64) NOT NULL,
	reviewed_source_sha256 VARCHAR(64) NOT NULL,
	reviewed_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL,
	PRIMARY KEY (id),
	CONSTRAINT uq_pic_review_company UNIQUE (company_id, id),
	CONSTRAINT uq_pic_review_request UNIQUE (company_id, request_id),
	CONSTRAINT uq_pic_review_line UNIQUE (company_id, line_id),
	CONSTRAINT fk_pic_review_request FOREIGN KEY(company_id, request_id) REFERENCES payroll_income_classification_requests (company_id, id),
	CONSTRAINT fk_pic_review_line FOREIGN KEY(company_id, line_id) REFERENCES payroll_calculation_lines (company_id, id),
	FOREIGN KEY(company_id) REFERENCES companies (id),
	FOREIGN KEY(reviewed_by) REFERENCES users (id)
)

""",
)
_PREVIOUS_FUNCTIONS=(
r"""CREATE OR REPLACE FUNCTION erp_psp_month_source(d payroll_psp_monthly_decisions, require_current boolean) RETURNS void LANGUAGE plpgsql AS $$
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
END $$;""",
r"""CREATE OR REPLACE FUNCTION erp_psp_allocations_check(d payroll_psp_monthly_decisions) RETURNS void LANGUAGE plpgsql AS $$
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
END $$;""",
r"""CREATE OR REPLACE FUNCTION erp_signed_income_source() RETURNS trigger LANGUAGE plpgsql AS $$
    BEGIN
        IF NEW.source_amount<0 AND NOT EXISTS (
            WITH RECURSIVE lineage AS (
                SELECT l.*, ARRAY[l.id] AS visited FROM payroll_calculation_lines l
                    WHERE l.company_id=NEW.company_id AND l.id=NEW.payroll_calculation_line_id
                    AND l.line_type='manual_adjustment' AND l.amount<0
                UNION ALL
                SELECT p.*, a.visited || p.id FROM lineage a
                JOIN payroll_corrections c ON c.company_id=a.company_id
                    AND c.replacement_payroll_calculation_id=a.payroll_calculation_id
                JOIN payroll_calculation_lines p ON p.company_id=a.company_id
                    AND p.payroll_calculation_id=c.original_payroll_calculation_id
                    AND p.line_type=a.line_type AND p.amount=a.amount
                    AND (SELECT count(*) FROM payroll_calculation_lines sibling
                         WHERE sibling.company_id=a.company_id AND sibling.payroll_calculation_id=p.payroll_calculation_id
                           AND sibling.line_type='manual_adjustment')=1
                    AND (SELECT count(*) FROM payroll_calculation_lines sibling
                         WHERE sibling.company_id=a.company_id AND sibling.payroll_calculation_id=a.payroll_calculation_id
                           AND sibling.line_type='manual_adjustment')=1
                    AND p.currency_code=a.currency_code AND p.quantity IS NOT DISTINCT FROM a.quantity
                    AND p.rate IS NOT DISTINCT FROM a.rate AND p.description IS NOT DISTINCT FROM a.description
                WHERE NOT p.id=ANY(a.visited)
            ) SELECT 1 FROM lineage l JOIN payroll_income_date_approvals a
                ON a.company_id=l.company_id AND a.line_id=l.id) THEN
            RAISE EXCEPTION 'Negative tax source requires approved manual income dates';
        END IF;
        RETURN NEW;
    END $$""",
)
_FUNCTIONS=(
r"""CREATE FUNCTION erp_income_classification_lineage(co integer,target_line integer) RETURNS TABLE(source_line_id integer,depth integer) LANGUAGE sql STABLE AS $$
WITH RECURSIVE lineage AS (
 SELECT l.id,l.payroll_calculation_id,ARRAY[l.id] AS visited,0 AS depth
 FROM payroll_calculation_lines l WHERE l.company_id=co AND l.id=target_line
 UNION ALL
 SELECT p.id,p.payroll_calculation_id,a.visited||p.id,a.depth+1 FROM lineage a
 JOIN payroll_calculation_lines n ON n.company_id=co AND n.id=a.id
 JOIN payroll_calculations nc ON nc.company_id=n.company_id AND nc.id=n.payroll_calculation_id
 JOIN payroll_corrections link ON link.company_id=n.company_id AND link.replacement_payroll_calculation_id=nc.id
 JOIN payroll_calculations pc ON pc.company_id=link.company_id AND pc.id=link.original_payroll_calculation_id
   AND pc.payroll_period_id=nc.payroll_period_id AND pc.employment_contract_id=nc.employment_contract_id
   AND pc.payroll_input_id=nc.payroll_input_id AND pc.currency_code=nc.currency_code AND pc.revision=nc.revision-1
   AND pc.minimum_wage_assessment::jsonb#>'{request,manual_adjustment_category}' IS NOT DISTINCT FROM nc.minimum_wage_assessment::jsonb#>'{request,manual_adjustment_category}'
   AND pc.minimum_wage_assessment::jsonb#>'{request,manual_adjustment_reference}' IS NOT DISTINCT FROM nc.minimum_wage_assessment::jsonb#>'{request,manual_adjustment_reference}'
 JOIN payroll_calculation_lines p ON p.company_id=pc.company_id AND p.payroll_calculation_id=pc.id
   AND p.line_type='manual_adjustment' AND n.line_type='manual_adjustment'
   AND p.amount=n.amount AND p.currency_code=n.currency_code
   AND p.quantity IS NOT DISTINCT FROM n.quantity AND p.rate IS NOT DISTINCT FROM n.rate
   AND p.description IS NOT DISTINCT FROM n.description
   AND p.source_effective_from IS NOT DISTINCT FROM n.source_effective_from
   AND p.source_effective_to IS NOT DISTINCT FROM n.source_effective_to
 WHERE NOT p.id=ANY(a.visited)
   AND (SELECT count(*) FROM payroll_calculation_lines x WHERE x.company_id=co AND x.payroll_calculation_id=pc.id AND x.line_type='manual_adjustment')=1
   AND (SELECT count(*) FROM payroll_calculation_lines x WHERE x.company_id=co AND x.payroll_calculation_id=nc.id AND x.line_type='manual_adjustment')=1
) SELECT lineage.id,lineage.depth FROM lineage ORDER BY lineage.depth
$$;""",
r"""CREATE FUNCTION erp_income_classification_days(j jsonb) RETURNS jsonb LANGUAGE plpgsql IMMUTABLE AS $$
DECLARE part jsonb; result jsonb; seen date[]:='{}'; day date; amount numeric;
BEGIN
  IF jsonb_typeof(j) IS DISTINCT FROM 'array' OR jsonb_array_length(j) NOT BETWEEN 1 AND 31 THEN
    RAISE EXCEPTION 'Income classification requires actual distinct earning dates' USING ERRCODE='23514'; END IF;
  FOR part IN SELECT value FROM jsonb_array_elements(j) LOOP
    IF NOT erp_psp_keys(part,ARRAY['income_date','amount'])
      OR jsonb_typeof(part->'income_date') IS DISTINCT FROM 'string' OR part->>'income_date' !~ '^[0-9]{4}-[0-9]{2}-[0-9]{2}$'
      OR jsonb_typeof(part->'amount') NOT IN ('string','number') OR part->>'amount' !~ '^-?[0-9]+([.][0-9]+)?$' THEN
      RAISE EXCEPTION 'Malformed dated income classification proof' USING ERRCODE='23514'; END IF;
    day:=(part->>'income_date')::date;amount:=(part->>'amount')::numeric;
    IF day=ANY(seen) OR amount<>round(amount,2) THEN RAISE EXCEPTION 'Repeated date or non-monetary income amount' USING ERRCODE='23514'; END IF;
    seen:=array_append(seen,day);
  END LOOP;
  SELECT jsonb_agg(jsonb_build_object('income_date',(x->>'income_date')::date::text,
    'amount',trim_scale((x->>'amount')::numeric)::text) ORDER BY (x->>'income_date')::date)
    INTO result FROM jsonb_array_elements(j) x;
  RETURN result;
END $$;""",
r"""CREATE FUNCTION erp_income_classification_source(req payroll_income_classification_requests, fresh boolean)
RETURNS void LANGUAGE plpgsql AS $$
DECLARE s jsonb:=req.source_snapshot::jsonb; p jsonb:=req.payload::jsonb; evidence jsonb:=s->'date_evidence'; days jsonb;
  earning payroll_calculation_lines%ROWTYPE; calc payroll_calculations%ROWTYPE; period payroll_periods%ROWTYPE; contract employment_contracts%ROWTYPE;
  dr payroll_income_date_requests%ROWTYPE; da payroll_income_date_approvals%ROWTYPE; policy jsonb;
BEGIN
  SELECT * INTO earning FROM payroll_calculation_lines WHERE company_id=req.company_id AND id=req.line_id;
  SELECT * INTO calc FROM payroll_calculations WHERE company_id=req.company_id AND id=earning.payroll_calculation_id;
  SELECT * INTO period FROM payroll_periods WHERE company_id=req.company_id AND id=calc.payroll_period_id;
  SELECT * INTO contract FROM employment_contracts WHERE company_id=req.company_id AND id=calc.employment_contract_id;
  policy:=jsonb_build_object('category',calc.minimum_wage_assessment#>'{request,manual_adjustment_category}',
    'reference',calc.minimum_wage_assessment#>'{request,manual_adjustment_reference}');
  IF earning.id IS NULL OR earning.line_type<>'manual_adjustment' OR earning.currency_code<>'UAH' OR calc.currency_code<>'UAH'
    OR contract.employee_id IS DISTINCT FROM req.employee_id OR period.id IS DISTINCT FROM req.payroll_period_id
    OR NOT erp_psp_keys(p,ARRAY['version','line_id','request_key','classification','document_reference','dates'])
    OR p->>'version' IS DISTINCT FROM 'payroll-income-classification-v1' OR p->>'classification' IS DISTINCT FROM 'ordinary_salary'
    OR jsonb_typeof(p->'line_id') IS DISTINCT FROM 'number' OR p->>'line_id' !~ '^[1-9][0-9]*$' OR (p->>'line_id')::integer IS DISTINCT FROM req.line_id
    OR jsonb_typeof(p->'request_key') IS DISTINCT FROM 'string' OR length(trim(p->>'request_key')) NOT BETWEEN 1 AND 90
    OR p->>'request_key' IS DISTINCT FROM req.request_key OR p->>'request_key'<>trim(p->>'request_key')
    OR jsonb_typeof(p->'document_reference') IS DISTINCT FROM 'string' OR length(trim(p->>'document_reference')) NOT BETWEEN 10 AND 1000
    OR p->>'document_reference'<>trim(p->>'document_reference')
    OR erp_psp_digest(p) IS DISTINCT FROM req.fingerprint OR erp_psp_digest(s) IS DISTINCT FROM req.source_sha256
    OR NOT erp_psp_keys(s,ARRAY['schema','company_id','employee_id','payroll_period_id','line_id','earning_line','calculation','period','contract','minimum_wage_classification','dates','date_evidence'])
    OR s->>'schema' IS DISTINCT FROM 'payroll-income-classification-source-v1'
    OR (s->>'company_id')::integer IS DISTINCT FROM req.company_id OR (s->>'employee_id')::integer IS DISTINCT FROM req.employee_id
    OR (s->>'payroll_period_id')::integer IS DISTINCT FROM req.payroll_period_id OR (s->>'line_id')::integer IS DISTINCT FROM req.line_id
    OR to_jsonb(earning) IS DISTINCT FROM to_jsonb(jsonb_populate_record(NULL::payroll_calculation_lines,s->'earning_line'))
    OR (to_jsonb(calc)-'history_creation_xid') IS DISTINCT FROM (to_jsonb(jsonb_populate_record(NULL::payroll_calculations,s->'calculation'))-'history_creation_xid')
    OR calc.minimum_wage_assessment->>'status' IS DISTINCT FROM 'assessed'
    OR policy->>'category' IS DISTINCT FROM 'ordinary_salary' OR jsonb_typeof(policy->'reference') IS DISTINCT FROM 'string'
    OR length(trim(policy->>'reference'))=0 OR policy IS DISTINCT FROM s->'minimum_wage_classification' THEN
    RAISE EXCEPTION 'Income classification must bind exact native ordinary-salary evidence and hashes' USING ERRCODE='23514'; END IF;
  IF fresh AND (to_jsonb(period) IS DISTINCT FROM to_jsonb(jsonb_populate_record(NULL::payroll_periods,s->'period'))
    OR to_jsonb(contract) IS DISTINCT FROM to_jsonb(jsonb_populate_record(NULL::employment_contracts,s->'contract'))
    OR EXISTS (SELECT 1 FROM erp_income_classification_lineage(req.company_id,req.line_id) path JOIN payroll_income_classification_reviews r
      ON r.company_id=req.company_id AND r.line_id=path.source_line_id)) THEN
    RAISE EXCEPTION 'Classification source changed or unchanged earning already has an immutable review' USING ERRCODE='23514'; END IF;
  days:=erp_income_classification_days(s->'dates');
  IF days IS DISTINCT FROM s->'dates'
    OR earning.amount IS DISTINCT FROM (SELECT sum((x->>'amount')::numeric) FROM jsonb_array_elements(days) x)
    OR EXISTS (SELECT 1 FROM jsonb_array_elements(days) x WHERE (x->>'amount')::numeric*earning.amount<0
      OR (earning.amount=0 AND (x->>'amount')::numeric<>0)
      OR (x->>'income_date')::date NOT BETWEEN greatest(period.start_date,contract.start_date) AND least(period.end_date,coalesce(contract.end_date,period.end_date))) THEN
    RAISE EXCEPTION 'Income dates must preserve exact signed source and actual employment month' USING ERRCODE='23514'; END IF;
  IF evidence->>'mode'='approved_income_dates' THEN
    SELECT * INTO dr FROM payroll_income_date_requests WHERE company_id=req.company_id AND id=(evidence#>>'{request,id}')::integer;
    SELECT * INTO da FROM payroll_income_date_approvals WHERE company_id=req.company_id AND id=(evidence#>>'{approval,id}')::integer;
    IF NOT erp_psp_keys(evidence,ARRAY['mode','source_line_id','request','approval']) OR dr.id IS NULL OR da.id IS NULL
      OR da.request_id<>dr.id OR da.line_id<>dr.line_id OR da.reviewed_by=dr.created_by
      OR dr.line_id IS DISTINCT FROM (evidence->>'source_line_id')::integer
      OR dr.line_id IS DISTINCT FROM (dr.payload->>'line_id')::integer OR erp_psp_digest(dr.payload::jsonb) IS DISTINCT FROM dr.fingerprint
      OR NOT EXISTS (SELECT 1 FROM erp_income_classification_lineage(req.company_id,req.line_id) path WHERE path.source_line_id=dr.line_id)
      OR to_jsonb(dr) IS DISTINCT FROM to_jsonb(jsonb_populate_record(NULL::payroll_income_date_requests,evidence->'request'))
      OR to_jsonb(da) IS DISTINCT FROM to_jsonb(jsonb_populate_record(NULL::payroll_income_date_approvals,evidence->'approval'))
      OR erp_income_classification_days(dr.payload::jsonb->'dates') IS DISTINCT FROM days
      OR (p->'dates'<>'null'::jsonb AND erp_income_classification_days(p->'dates') IS DISTINCT FROM days) THEN
      RAISE EXCEPTION 'Classification cannot replace its exact independently approved earning dates' USING ERRCODE='23514'; END IF;
  ELSIF evidence->>'mode'='reviewed_inline' THEN
    IF NOT erp_psp_keys(evidence,ARRAY['mode']) OR erp_income_classification_days(p->'dates') IS DISTINCT FROM days THEN
      RAISE EXCEPTION 'New actual dated evidence must be part of the reviewed classification payload' USING ERRCODE='23514'; END IF;
  ELSE RAISE EXCEPTION 'Unknown income date evidence mode' USING ERRCODE='23514'; END IF;
  IF EXISTS (SELECT 1 FROM erp_income_classification_lineage(req.company_id,req.line_id) path
    JOIN payroll_income_date_approvals a ON a.company_id=req.company_id AND a.line_id=path.source_line_id
    JOIN payroll_income_date_requests r ON r.company_id=a.company_id AND r.id=a.request_id
    WHERE erp_income_classification_days(r.payload::jsonb->'dates') IS DISTINCT FROM days) THEN
    RAISE EXCEPTION 'Existing dated earning evidence conflicts with classification' USING ERRCODE='23514'; END IF;
END $$;""",
r"""CREATE FUNCTION erp_income_classification_data(co integer,target_line integer,proof jsonb DEFAULT NULL,required boolean DEFAULT true)
RETURNS jsonb LANGUAGE plpgsql AS $$
DECLARE req payroll_income_classification_requests%ROWTYPE; reviewed payroll_income_classification_reviews%ROWTYPE;
  earning payroll_calculation_lines%ROWTYPE; calc payroll_calculations%ROWTYPE; contract employment_contracts%ROWTYPE;
  distance integer; review_id integer; path_ids jsonb; policy jsonb;
BEGIN
  SELECT r.id,path.depth INTO review_id,distance FROM erp_income_classification_lineage(co,target_line) path
    JOIN payroll_income_classification_reviews r ON r.company_id=co AND r.line_id=path.source_line_id ORDER BY path.depth LIMIT 1;
  SELECT * INTO reviewed FROM payroll_income_classification_reviews WHERE company_id=co AND id=review_id;
  IF reviewed.id IS NULL THEN
    IF required THEN RAISE EXCEPTION 'Manual earning requires independently reviewed ordinary-salary classification' USING ERRCODE='23514'; END IF;
    RETURN NULL;
  END IF;
  SELECT * INTO req FROM payroll_income_classification_requests WHERE company_id=co AND id=reviewed.request_id;
  SELECT * INTO earning FROM payroll_calculation_lines WHERE company_id=co AND id=target_line;
  SELECT * INTO calc FROM payroll_calculations WHERE company_id=co AND id=earning.payroll_calculation_id;
  SELECT * INTO contract FROM employment_contracts WHERE company_id=co AND id=calc.employment_contract_id;
  policy:=jsonb_build_object('category',calc.minimum_wage_assessment#>'{request,manual_adjustment_category}',
    'reference',calc.minimum_wage_assessment#>'{request,manual_adjustment_reference}');
  IF req.id IS NULL OR reviewed.line_id<>req.line_id OR reviewed.reviewed_by=req.created_by
    OR reviewed.reviewed_fingerprint IS DISTINCT FROM req.fingerprint OR reviewed.reviewed_source_sha256 IS DISTINCT FROM req.source_sha256
    OR earning.line_type IS DISTINCT FROM 'manual_adjustment' OR calc.payroll_period_id IS DISTINCT FROM req.payroll_period_id
    OR contract.employee_id IS DISTINCT FROM req.employee_id OR policy IS DISTINCT FROM req.source_snapshot::jsonb->'minimum_wage_classification'
    OR calc.minimum_wage_assessment->>'status' IS DISTINCT FROM 'assessed' THEN
    RAISE EXCEPTION 'Classification review or unchanged source lineage mismatch' USING ERRCODE='23514'; END IF;
  PERFORM erp_income_classification_source(req,false);
  SELECT jsonb_agg(path.source_line_id ORDER BY path.depth) INTO path_ids
    FROM erp_income_classification_lineage(co,target_line) path WHERE path.depth<=distance;
  IF proof IS NOT NULL AND (NOT erp_psp_keys(proof,ARRAY['schema','request','review','lineage_ids'])
    OR proof->>'schema' IS DISTINCT FROM 'payroll-reviewed-income-classification-v1' OR proof->'lineage_ids' IS DISTINCT FROM path_ids
    OR to_jsonb(req) IS DISTINCT FROM to_jsonb(jsonb_populate_record(NULL::payroll_income_classification_requests,proof->'request'))
    OR to_jsonb(reviewed) IS DISTINCT FROM to_jsonb(jsonb_populate_record(NULL::payroll_income_classification_reviews,proof->'review'))) THEN
    RAISE EXCEPTION 'Manual wage source requires its exact retained request, independent review and complete lineage' USING ERRCODE='23514'; END IF;
  RETURN req.source_snapshot::jsonb->'dates';
END $$;""",
r"""CREATE FUNCTION erp_psp_manual_income_allocations(d payroll_psp_monthly_decisions) RETURNS void LANGUAGE plpgsql AS $$
DECLARE income jsonb; allocation jsonb; source jsonb; piece jsonb; days jsonb; day jsonb; counts jsonb;
  source_total numeric; piece_amount numeric; source_start date; source_end date; first_day date; last_day date;
  earning payroll_calculation_lines%ROWTYPE; identifier integer;
BEGIN
  FOR income IN SELECT value FROM jsonb_array_elements(d.source_snapshot->'incomes') LOOP
    identifier:=(income->>'payroll_calculation_line_id')::integer;
    SELECT * INTO earning FROM payroll_calculation_lines WHERE company_id=d.company_id AND id=identifier;
    IF earning.line_type<>'manual_adjustment' THEN CONTINUE; END IF;
    days:=erp_income_classification_data(d.company_id,identifier,income#>'{source_proof,classification_proof}');
    counts:='{}';
    FOR allocation IN SELECT value FROM jsonb_array_elements(d.decision->'allocations') LOOP
      FOR source IN SELECT value FROM jsonb_array_elements(allocation->'sources') WHERE (value->>'payroll_calculation_line_id')::integer=identifier LOOP
        IF jsonb_typeof(source->'reviewed_income_parts') IS DISTINCT FROM 'array'
          OR jsonb_array_length(source->'reviewed_income_parts') NOT BETWEEN 1 AND 31 THEN
          RAISE EXCEPTION 'Signed wage allocation requires every reviewed dated part' USING ERRCODE='23514'; END IF;
        source_total:=0;source_start:=NULL;source_end:=NULL;
        FOR piece IN SELECT value FROM jsonb_array_elements(source->'reviewed_income_parts') LOOP
          IF NOT erp_psp_keys(piece,ARRAY['income_effective_from','income_effective_to','source_amount'])
            OR jsonb_typeof(piece->'income_effective_from') IS DISTINCT FROM 'string'
            OR jsonb_typeof(piece->'income_effective_to') IS DISTINCT FROM 'string'
            OR piece->>'income_effective_from' !~ '^[0-9]{4}-[0-9]{2}-[0-9]{2}$'
            OR piece->>'income_effective_to' !~ '^[0-9]{4}-[0-9]{2}-[0-9]{2}$'
            OR jsonb_typeof(piece->'source_amount') IS DISTINCT FROM 'string' OR piece->>'source_amount' !~ '^-?[0-9]+([.][0-9]+)?$' THEN
            RAISE EXCEPTION 'Malformed reviewed signed income piece' USING ERRCODE='23514'; END IF;
          first_day:=(piece->>'income_effective_from')::date;last_day:=(piece->>'income_effective_to')::date;
          piece_amount:=(piece->>'source_amount')::numeric;
          IF first_day>last_day OR first_day<d.income_month OR last_day>(d.income_month+interval '1 month - 1 day')::date
            OR piece_amount IS DISTINCT FROM (SELECT coalesce(sum((x->>'amount')::numeric),0) FROM jsonb_array_elements(days) x
              WHERE (x->>'income_date')::date BETWEEN first_day AND last_day) THEN
            RAISE EXCEPTION 'Signed allocation cannot move approved wage amounts between earning dates' USING ERRCODE='23514'; END IF;
          FOR day IN SELECT value FROM jsonb_array_elements(days) WHERE (value->>'income_date')::date BETWEEN first_day AND last_day LOOP
            counts:=counts||jsonb_build_object(day->>'income_date',coalesce((counts->>(day->>'income_date'))::integer,0)+1);
          END LOOP;
          source_total:=source_total+piece_amount;
          source_start:=least(source_start,first_day);source_end:=greatest(source_end,last_day);
        END LOOP;
        IF source_total IS DISTINCT FROM (source->>'source_amount')::numeric
          OR source_start IS DISTINCT FROM (source->>'income_effective_from')::date
          OR source_end IS DISTINCT FROM (source->>'income_effective_to')::date THEN
          RAISE EXCEPTION 'Signed source total and date range differ from its complete reviewed pieces' USING ERRCODE='23514'; END IF;
      END LOOP;
    END LOOP;
    IF EXISTS (SELECT 1 FROM jsonb_array_elements(days) x WHERE (counts->>(x->>'income_date'))::integer IS DISTINCT FROM 1) THEN
      RAISE EXCEPTION 'Every approved signed earning date must occur exactly once across PIT allocations' USING ERRCODE='23514'; END IF;
  END LOOP;
END $$;""",
r"""CREATE FUNCTION erp_income_classification_request_insert() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
  PERFORM id FROM companies WHERE id=NEW.company_id FOR UPDATE;
  PERFORM erp_income_classification_source(NEW,true);
  RETURN NEW;
END $$;""",
r"""CREATE FUNCTION erp_income_classification_review_insert() RETURNS trigger LANGUAGE plpgsql AS $$
DECLARE req payroll_income_classification_requests%ROWTYPE;
BEGIN
  PERFORM id FROM companies WHERE id=NEW.company_id FOR UPDATE;
  SELECT * INTO req FROM payroll_income_classification_requests WHERE company_id=NEW.company_id AND id=NEW.request_id;
  IF req.id IS NULL OR req.line_id IS DISTINCT FROM NEW.line_id OR req.created_by=NEW.reviewed_by
    OR req.fingerprint IS DISTINCT FROM NEW.reviewed_fingerprint OR req.source_sha256 IS DISTINCT FROM NEW.reviewed_source_sha256 THEN
    RAISE EXCEPTION 'Exact independent income classification review required' USING ERRCODE='23514'; END IF;
  PERFORM erp_income_classification_source(req,true);
  RETURN NEW;
END $$;""",
r"""CREATE FUNCTION erp_income_date_classification_consistency() RETURNS trigger LANGUAGE plpgsql AS $$
DECLARE days jsonb; r payroll_income_date_requests%ROWTYPE;
BEGIN
  PERFORM id FROM companies WHERE id=NEW.company_id FOR UPDATE;
  days:=erp_income_classification_data(NEW.company_id,NEW.line_id,NULL,false);
  IF days IS NOT NULL THEN
    SELECT * INTO r FROM payroll_income_date_requests WHERE company_id=NEW.company_id AND id=NEW.request_id;
    IF erp_income_classification_days(r.payload::jsonb->'dates') IS DISTINCT FROM days THEN
      RAISE EXCEPTION 'New date approval cannot contradict retained reviewed income classification' USING ERRCODE='23514'; END IF;
  END IF;
  RETURN NEW;
END $$;""",
r"""CREATE OR REPLACE FUNCTION erp_psp_month_source(d payroll_psp_monthly_decisions, require_current boolean) RETURNS void LANGUAGE plpgsql AS $$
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
    IF l.line_type='manual_adjustment' THEN
      IF jsonb_typeof(income#>'{source_proof,classification_proof}') IS DISTINCT FROM 'object' THEN
        RAISE EXCEPTION 'Manual income lacks retained independent classification proof' USING ERRCODE='23514'; END IF;
      PERFORM erp_income_classification_data(d.company_id,l.id,income#>'{source_proof,classification_proof}');
      expected_kind:='salary';
    END IF;
    IF expected_kind IS NULL THEN RAISE EXCEPTION 'PSP manual or unclassified earnings require native reviewed attribution' USING ERRCODE='23514'; END IF;
    IF (income->>'calculation_id')::integer IS DISTINCT FROM c.id OR (income->>'income_month')::date IS DISTINCT FROM d.income_month
      OR (income->>'amount')::numeric IS DISTINCT FROM l.amount OR income->>'classification' IS DISTINCT FROM expected_kind
      OR (income->>'source_effective_from')::date IS DISTINCT FROM l.source_effective_from
      OR (income->>'source_effective_to')::date IS DISTINCT FROM l.source_effective_to
      OR (l.source_effective_from IS NOT NULL AND l.source_effective_from NOT BETWEEN p.start_date AND p.end_date)
      OR (l.source_effective_to IS NOT NULL AND l.source_effective_to NOT BETWEEN p.start_date AND p.end_date)
      OR income#>>'{source_proof,schema}' IS DISTINCT FROM (CASE WHEN l.line_type='manual_adjustment' THEN 'payroll-psp-income-source-v2' ELSE 'payroll-psp-income-source-v1' END)
      OR (income#>>'{source_proof,calculation_id}')::integer IS DISTINCT FROM c.id
      OR income#>>'{source_proof,correction_basis_sha256}' IS DISTINCT FROM erp_psp_digest(coalesce(c.minimum_wage_assessment::jsonb,'null'::jsonb))
      OR to_jsonb(l) IS DISTINCT FROM to_jsonb(jsonb_populate_record(NULL::payroll_calculation_lines,income#>'{source_proof,earning_line}')) THEN
      RAISE EXCEPTION 'PSP income amount, classification, month or exact native proof mismatch' USING ERRCODE='23514'; END IF;
  END LOOP;
END $$;""",
r"""CREATE OR REPLACE FUNCTION erp_psp_allocations_check(d payroll_psp_monthly_decisions) RETURNS void LANGUAGE plpgsql AS $$
DECLARE allocation jsonb; source jsonb; l payroll_calculation_lines%ROWTYPE; rate payroll_statutory_rates%ROWTYPE;
  profile payroll_employee_tax_profiles%ROWTYPE; rule payroll_statutory_base_rules%ROWTYPE;
  gross numeric; before_psp numeric; after_psp numeric; benefit numeric; total_benefit numeric:=0; severance boolean; expected_before numeric;
BEGIN
  PERFORM erp_psp_manual_income_allocations(d);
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
        OR (source->>'source_amount')::numeric IS NULL OR ((source->>'source_amount')::numeric<0 AND l.line_type<>'manual_adjustment')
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
END $$;""",
r"""CREATE OR REPLACE FUNCTION erp_signed_income_source() RETURNS trigger LANGUAGE plpgsql AS $$
    BEGIN
        IF NEW.source_amount<0 AND EXISTS (SELECT 1 FROM payroll_calculation_lines l WHERE l.company_id=NEW.company_id
            AND l.id=NEW.payroll_calculation_line_id AND l.line_type='manual_adjustment' AND l.amount<0)
          AND erp_income_classification_data(NEW.company_id,NEW.payroll_calculation_line_id,NULL,false) IS NOT NULL THEN
            RETURN NEW;
        END IF;
        IF NEW.source_amount<0 AND NOT EXISTS (
            WITH RECURSIVE lineage AS (
                SELECT l.*, ARRAY[l.id] AS visited FROM payroll_calculation_lines l
                    WHERE l.company_id=NEW.company_id AND l.id=NEW.payroll_calculation_line_id
                    AND l.line_type='manual_adjustment' AND l.amount<0
                UNION ALL
                SELECT p.*, a.visited || p.id FROM lineage a
                JOIN payroll_corrections c ON c.company_id=a.company_id
                    AND c.replacement_payroll_calculation_id=a.payroll_calculation_id
                JOIN payroll_calculation_lines p ON p.company_id=a.company_id
                    AND p.payroll_calculation_id=c.original_payroll_calculation_id
                    AND p.line_type=a.line_type AND p.amount=a.amount
                    AND (SELECT count(*) FROM payroll_calculation_lines sibling
                         WHERE sibling.company_id=a.company_id AND sibling.payroll_calculation_id=p.payroll_calculation_id
                           AND sibling.line_type='manual_adjustment')=1
                    AND (SELECT count(*) FROM payroll_calculation_lines sibling
                         WHERE sibling.company_id=a.company_id AND sibling.payroll_calculation_id=a.payroll_calculation_id
                           AND sibling.line_type='manual_adjustment')=1
                    AND p.currency_code=a.currency_code AND p.quantity IS NOT DISTINCT FROM a.quantity
                    AND p.rate IS NOT DISTINCT FROM a.rate AND p.description IS NOT DISTINCT FROM a.description
                WHERE NOT p.id=ANY(a.visited)
            ) SELECT 1 FROM lineage l JOIN payroll_income_date_approvals a
                ON a.company_id=l.company_id AND a.line_id=l.id) THEN
            RAISE EXCEPTION 'Negative tax source requires approved manual income dates';
        END IF;
        RETURN NEW;
    END $$""",
)

def upgrade():
    for sql in _TABLES+_FUNCTIONS:op.execute(sql)
    for table in ('payroll_income_classification_requests','payroll_income_classification_reviews'):
        op.execute(f'CREATE TRIGGER {table}_immutable BEFORE UPDATE OR DELETE ON {table} FOR EACH ROW EXECUTE FUNCTION erp_sick_application_immutable()')
        op.execute(f'CREATE TRIGGER {table}_truncate BEFORE TRUNCATE ON {table} FOR EACH STATEMENT EXECUTE FUNCTION erp_sick_application_immutable()')
    op.execute('CREATE TRIGGER income_classification_request BEFORE INSERT ON payroll_income_classification_requests FOR EACH ROW EXECUTE FUNCTION erp_income_classification_request_insert()')
    op.execute('CREATE TRIGGER income_classification_review BEFORE INSERT ON payroll_income_classification_reviews FOR EACH ROW EXECUTE FUNCTION erp_income_classification_review_insert()')
    op.execute('CREATE TRIGGER income_date_classification_consistency BEFORE INSERT ON payroll_income_date_approvals FOR EACH ROW EXECUTE FUNCTION erp_income_date_classification_consistency()')
    op.execute("""DO $$ BEGIN IF EXISTS(SELECT 1 FROM pg_roles WHERE rolname='erp_user') THEN
      GRANT SELECT,INSERT ON payroll_income_classification_requests,payroll_income_classification_reviews TO erp_user;
      GRANT USAGE,SELECT ON SEQUENCE payroll_income_classification_requests_id_seq,payroll_income_classification_reviews_id_seq TO erp_user;
      REVOKE UPDATE,DELETE,TRUNCATE ON payroll_income_classification_requests,payroll_income_classification_reviews FROM erp_user;
    END IF; END $$""")

def downgrade():
    op.execute('LOCK TABLE payroll_income_classification_requests,payroll_income_classification_reviews,payroll_psp_monthly_decisions IN ACCESS EXCLUSIVE MODE')
    if op.get_bind().scalar(sa.text('SELECT EXISTS(SELECT 1 FROM payroll_income_classification_requests)')):
        raise RuntimeError('Cannot discard retained income classification documentary history')
    op.execute('DROP TRIGGER income_date_classification_consistency ON payroll_income_date_approvals')
    op.execute('DROP TRIGGER income_classification_request ON payroll_income_classification_requests')
    op.execute('DROP TRIGGER income_classification_review ON payroll_income_classification_reviews')
    for sql in _PREVIOUS_FUNCTIONS:op.execute(sql)
    for signature in ('erp_psp_manual_income_allocations(payroll_psp_monthly_decisions)',
        'erp_income_date_classification_consistency()', 'erp_income_classification_review_insert()',
        'erp_income_classification_request_insert()', 'erp_income_classification_data(integer,integer,jsonb,boolean)',
        'erp_income_classification_source(payroll_income_classification_requests,boolean)'):
        op.execute('DROP FUNCTION '+signature)
    op.drop_table('payroll_income_classification_reviews')
    op.drop_table('payroll_income_classification_requests')
    op.execute('DROP FUNCTION erp_income_classification_days(jsonb)')
    op.execute('DROP FUNCTION erp_income_classification_lineage(integer,integer)')

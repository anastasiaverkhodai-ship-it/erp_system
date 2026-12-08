"""Retain source-bound internal XML without changing normative generation gates.

Revision ID: p13regxml261208
Revises: p13pspepi261208
"""
from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql
revision='p13regxml261208'
down_revision='p13pspepi261208'
branch_labels=None
depends_on=None

IMMUTABLE = r'''
CREATE FUNCTION erp_regxml_immutable() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
 RAISE EXCEPTION 'Internal regulatory XML artifacts are append-only';
END $$
'''
XML_CELL = r'''
CREATE FUNCTION erp_regxml_cell(d xml, section_name text, element_name text, row_index integer)
RETURNS text LANGUAGE sql IMMUTABLE AS $$
 SELECT coalesce((SELECT t.cell_value FROM XMLTABLE('/DECLAR/*/*' PASSING d
   COLUMNS parent_name text PATH 'name(..)', tag_name text PATH 'name(.)',
     position_text text PATH '@ROWNUM', cell_value text PATH 'string(.)') t
   WHERE t.parent_name=section_name AND t.tag_name=element_name
     AND ((row_index IS NULL AND t.position_text IS NULL) OR t.position_text=row_index::text)), '');
$$
'''

PAID_MONTH = r'''
CREATE FUNCTION erp_regxml_paid_month(b jsonb) RETURNS text LANGUAGE plpgsql IMMUTABLE STRICT AS $$
DECLARE d date:=(b->>'payment_date')::date; m date:=((b->>'accrual_month')||'-01')::date;
 f date:=(m+interval '1 month')::date; deadline date;
BEGIN
 IF d<f OR date_trunc('month',d)::date<>f OR b->'income_line_types'='["severance"]'::jsonb THEN RETURN to_char(d,'YYYY-MM'); END IF;
 IF jsonb_array_length(b->'income_line_types')=0 OR EXISTS(SELECT 1 FROM jsonb_array_elements_text(b->'income_line_types') t(v) WHERE v NOT IN ('salary','supplement','minimum_wage')) THEN
   RAISE EXCEPTION 'Unsupported next-month income attribution';
 END IF;
 deadline:=(b#>>'{salary_deadline,date}')::date;
 IF deadline IS NULL OR deadline<m OR deadline>f+6 THEN RAISE EXCEPTION 'Verified retained salary deadline required'; END IF;
 RETURN CASE WHEN d<=deadline THEN to_char(m,'YYYY-MM') ELSE to_char(d,'YYYY-MM') END;
END $$
'''
FINANCIAL_GUARD = r'''
CREATE FUNCTION erp_regxml_financial(s jsonb,cid integer,pid integer) RETURNS void LANGUAGE plpgsql AS $$
DECLARE p payroll_periods%ROWTYPE; rec record; item jsonb; b jsonb; native_ids jsonb; captured_ids jsonb;
 emp integer; amount numeric; expected numeric; key text; tax_component text; supplied jsonb; real_ids integer[];
 current_calc integer; chain integer[]; cursor_id integer; parent_id integer; rel record; proof jsonb;
BEGIN
 SELECT * INTO STRICT p FROM payroll_periods WHERE company_id=cid AND id=pid;
 -- Reconstruct financial carry-forward from actual immutable correction edges.
 real_ids:=ARRAY[]::integer[];
 FOR current_calc IN SELECT value::integer FROM jsonb_array_elements_text(s->'calculation_ids') LOOP
   chain:=ARRAY[]::integer[]; cursor_id:=current_calc;
   WHILE cursor_id IS NOT NULL LOOP
     IF cursor_id=ANY(chain) OR cursor_id=ANY(real_ids) THEN RAISE EXCEPTION 'Cyclic or overlapping financial lineage'; END IF;
     chain:=array_append(chain,cursor_id); real_ids:=array_append(real_ids,cursor_id);
     SELECT edge.original_calculation_id, a.payroll_period_id AS ap,b.payroll_period_id AS bp,
       a.employment_contract_id AS ac,b.employment_contract_id AS bc,a.payroll_input_id AS ai,b.payroll_input_id AS bi,
       a.revision AS ar,b.revision AS br,a.currency_code AS av,b.currency_code AS bv INTO rel
       FROM payroll_sick_payroll_revisions edge JOIN payroll_calculations a ON a.company_id=edge.company_id AND a.id=edge.original_calculation_id
       JOIN payroll_calculations b ON b.company_id=edge.company_id AND b.id=edge.replacement_calculation_id
       JOIN payroll_corrections pc ON pc.company_id=edge.company_id AND pc.original_payroll_calculation_id=a.id AND pc.replacement_payroll_calculation_id=b.id
       WHERE edge.company_id=cid AND edge.replacement_calculation_id=cursor_id;
     IF NOT FOUND THEN cursor_id:=NULL;
     ELSE
       IF rel.ap<>pid OR rel.bp<>pid OR rel.ac<>rel.bc OR rel.ai<>rel.bi OR rel.ar+1<>rel.br OR rel.av<>rel.bv THEN RAISE EXCEPTION 'Invalid retained financial lineage'; END IF;
       cursor_id:=rel.original_calculation_id;
     END IF;
   END LOOP;
   IF s#>ARRAY['financial_lineage',current_calc::text] IS DISTINCT FROM to_jsonb(chain) THEN RAISE EXCEPTION 'Financial lineage witness differs from native chain'; END IF;
 END LOOP;
 IF EXISTS(SELECT 1 FROM payroll_advance_tax_remittances a JOIN journal_entries j ON j.company_id=a.company_id AND j.id=a.journal_entry_id
     WHERE a.company_id=cid AND a.component IN ('personal_income_tax','military_levy') AND j.entry_date BETWEEN p.start_date AND p.end_date
       AND j.status='posted' AND j.reversal_of_id IS NULL AND NOT EXISTS(SELECT 1 FROM journal_entries v WHERE v.company_id=cid AND v.reversal_of_id=j.id AND v.status='posted'))
    OR EXISTS(SELECT 1 FROM payroll_advances a JOIN journal_entries j ON j.company_id=a.company_id AND j.payroll_advance_id=a.id
     WHERE a.company_id=cid AND a.payment_date BETWEEN p.start_date AND p.end_date AND j.status='posted' AND j.reversal_of_id IS NULL
       AND NOT EXISTS(SELECT 1 FROM journal_entries v WHERE v.company_id=cid AND v.reversal_of_id=j.id AND v.status='posted'))
    OR EXISTS(SELECT 1 FROM payroll_disbursements d JOIN journal_entries j ON j.company_id=d.company_id AND j.payroll_disbursement_id=d.id
     WHERE d.company_id=cid AND d.payment_date BETWEEN p.start_date AND p.end_date AND j.status='posted' AND j.reversal_of_id IS NULL
       AND NOT EXISTS(SELECT 1 FROM journal_entries v WHERE v.company_id=cid AND v.reversal_of_id=j.id AND v.status='posted')
       AND NOT EXISTS(SELECT 1 FROM payroll_paid_income pi WHERE pi.company_id=cid AND pi.payroll_disbursement_id=d.id AND pi.journal_entry_id=j.id)) THEN
   RAISE EXCEPTION 'Unprojected advance or legacy payroll payment source'; END IF;
 -- Native posted salary allocations have their own immutable gross source.
 native_ids:='[]'::jsonb;
 FOR rec IN SELECT pi.*,d.employee_id,d.payroll_calculation_id,d.payment_date,d.amount,d.withheld_amount
    FROM payroll_paid_income pi JOIN payroll_disbursements d ON d.company_id=pi.company_id AND d.id=pi.payroll_disbursement_id
    JOIN journal_entries j ON j.company_id=pi.company_id AND j.id=pi.journal_entry_id
    WHERE pi.company_id=cid AND j.status='posted' AND j.reversal_of_id IS NULL
      AND NOT EXISTS(SELECT 1 FROM journal_entries rev WHERE rev.company_id=cid AND rev.reversal_of_id=j.id AND rev.status='posted')
      AND (d.payment_date BETWEEN p.start_date AND p.end_date OR ((pi.snapshot_json::jsonb)#>>'{body,accrual_month}'=to_char(p.start_date,'YYYY-MM')
        AND d.payment_date BETWEEN p.end_date+1 AND (p.end_date+interval '1 month')::date)) ORDER BY pi.id LOOP
   b:=rec.snapshot_json::jsonb->'body';
   IF erp_regxml_paid_month(b)<>to_char(p.start_date,'YYYY-MM') THEN CONTINUE; END IF;
   IF NOT rec.payroll_calculation_id=ANY(real_ids) OR (b->>'payment_id')::integer<>rec.payroll_disbursement_id
      OR (b->>'journal_id')::integer<>rec.journal_entry_id OR (b->>'calculation_id')::integer<>rec.payroll_calculation_id
      OR (b->>'payment_date')::date<>rec.payment_date OR (b->>'cash')::numeric<>rec.amount
      OR (b->>'non_tax_withheld')::numeric<>rec.withheld_amount
      OR (rec.snapshot_json::jsonb->>'sha256') IS DISTINCT FROM erp_psp_digest(b)
      OR b->'component_issue' IS DISTINCT FROM 'null'::jsonb THEN RAISE EXCEPTION 'Unprojected or invalid native gross payment'; END IF;
   native_ids:=native_ids||to_jsonb(rec.id);
   SELECT value INTO supplied FROM jsonb_array_elements(s#>ARRAY['paid_income','employee_sources',rec.employee_id::text]) WHERE (value->>'snapshot_id')::integer=rec.id;
   IF NOT FOUND OR (supplied->>'gross_paid')::numeric IS DISTINCT FROM (b#>>'{allocation,gross}')::numeric
      OR supplied->>'source_sha256' IS DISTINCT FROM erp_psp_digest(b)
      OR (supplied->>'calculation_id')::integer IS DISTINCT FROM rec.payroll_calculation_id THEN
       RAISE EXCEPTION 'Native paid-income proof changed or omitted'; END IF;
 END LOOP;
 SELECT coalesce(jsonb_agg((a.value->>'snapshot_id')::integer ORDER BY (a.value->>'snapshot_id')::integer),'[]'::jsonb)
 INTO captured_ids FROM jsonb_each(s#>'{paid_income,employee_sources}') e CROSS JOIN LATERAL jsonb_array_elements(e.value) a;
 IF captured_ids IS DISTINCT FROM native_ids THEN RAISE EXCEPTION 'Exact company-month paid-source membership required'; END IF;
 FOR emp IN SELECT value::integer FROM jsonb_array_elements_text(s->'employee_ids') LOOP
   SELECT coalesce(sum((value->>'gross_paid')::numeric),0) INTO amount FROM jsonb_array_elements(s#>ARRAY['paid_income','employee_sources',emp::text]);
   IF amount IS DISTINCT FROM (s#>>ARRAY['paid_income','totals',emp::text])::numeric THEN RAISE EXCEPTION 'Gross-paid employee sum mismatch'; END IF;
   FOREACH tax_component IN ARRAY ARRAY['personal_income_tax','military_levy'] LOOP
     SELECT coalesce(sum(l.amount),0) INTO expected FROM payroll_tax_remittance_lines l
      JOIN payroll_tax_remittance r ON r.company_id=l.company_id AND r.id=l.remittance_id
      JOIN journal_entries j ON j.company_id=r.company_id AND j.id=r.journal_entry_id
      JOIN payroll_calculations c ON c.company_id=l.company_id AND c.id=l.payroll_calculation_id
      JOIN employment_contracts ec ON ec.company_id=c.company_id AND ec.id=c.employment_contract_id
      WHERE l.company_id=cid AND ec.employee_id=emp AND r.component=tax_component
        AND j.entry_date BETWEEN p.start_date AND p.end_date AND j.status='posted' AND j.reversal_of_id IS NULL
        AND NOT EXISTS(SELECT 1 FROM journal_entries rev WHERE rev.company_id=cid AND rev.reversal_of_id=j.id AND rev.status='posted');
     key:=CASE WHEN tax_component='personal_income_tax' THEN 'pit_remitted' ELSE 'levy_remitted' END;
     SELECT (value->'values'->>key)::numeric INTO amount FROM jsonb_array_elements(s#>'{original_packet,rows}')
       WHERE value->>'role'='financial' AND (value->>'employee_id')::integer=emp;
     IF amount IS DISTINCT FROM expected THEN RAISE EXCEPTION 'Remitted tax differs from native bank payment date sources'; END IF;
   END LOOP;
 END LOOP;
 -- Every remittance allocation must belong to this exact current/ancestor set.
 IF EXISTS(SELECT 1 FROM payroll_tax_remittance_lines l JOIN payroll_tax_remittance r ON r.company_id=l.company_id AND r.id=l.remittance_id
   JOIN journal_entries j ON j.company_id=r.company_id AND j.id=r.journal_entry_id
   WHERE l.company_id=cid AND r.component IN ('personal_income_tax','military_levy') AND j.entry_date BETWEEN p.start_date AND p.end_date
    AND j.status='posted' AND j.reversal_of_id IS NULL AND NOT l.payroll_calculation_id=ANY(real_ids)
    AND NOT EXISTS(SELECT 1 FROM journal_entries rev WHERE rev.company_id=cid AND rev.reversal_of_id=j.id AND rev.status='posted')) THEN
   RAISE EXCEPTION 'Unprojected other-period tax remittance'; END IF;
END $$
'''

INSERT_GUARD = r'''
CREATE FUNCTION erp_regxml_insert() RETURNS trigger LANGUAGE plpgsql AS $$
DECLARE
 p payroll_periods%ROWTYPE; r payroll_regulatory_reports%ROWTYPE; co companies%ROWTYPE;
 prior payroll_regulatory_artifacts%ROWTYPE; s jsonb; fullpacket jsonb; packet jsonb; item jsonb; v jsonb;
 expected_ids jsonb; expected_contracts jsonb; expected_employees jsonb; ids integer[];
 employee integer; expected numeric; h text; n integer; tag text; key text; doc xml;
 actualrows jsonb; wantedrows jsonb := '[]'::jsonb; oldrows jsonb; newrows jsonb; x jsonb;
 tax_component text; expected_count integer; found_count integer; native_decision jsonb; expected_codes jsonb; selected_categories jsonb;
BEGIN
 SELECT * INTO STRICT co FROM companies WHERE id=NEW.company_id FOR UPDATE;
 SELECT * INTO STRICT p FROM payroll_periods WHERE company_id=NEW.company_id AND id=NEW.payroll_period_id FOR UPDATE;
 SELECT * INTO STRICT r FROM payroll_regulatory_reports WHERE company_id=NEW.company_id AND id=NEW.report_id FOR UPDATE;
 IF r.report_kind<>'4df' OR r.status<>'draft' OR r.payroll_period_id<>p.id OR NEW.report_kind<>'4df'
    OR p.status<>'finalized' OR p.start_date<>date_trunc('month',p.start_date)::date
    OR p.end_date<>(date_trunc('month',p.start_date)+interval '1 month - 1 day')::date
    OR p.start_date<'2026-07-01' OR p.year<>extract(year FROM p.start_date) OR p.month<>extract(month FROM p.start_date)
    OR EXISTS(SELECT 1 FROM payroll_regulatory_report_rows WHERE company_id=NEW.company_id AND payroll_regulatory_report_id=r.id) THEN
   RAISE EXCEPTION 'Internal XML requires exact finalized full-month draft report scope';
 END IF;
 SELECT * INTO prior FROM payroll_regulatory_artifacts WHERE company_id=NEW.company_id
   AND payroll_period_id=p.id AND report_kind=NEW.report_kind ORDER BY version DESC LIMIT 1;
 IF (prior.id IS NULL AND (NEW.version<>1 OR NEW.previous_artifact_id IS NOT NULL OR NEW.document_type<>'original'))
    OR (prior.id IS NOT NULL AND (NEW.version<>prior.version+1 OR NEW.previous_artifact_id IS DISTINCT FROM prior.id
      OR NEW.previous_sha256 IS DISTINCT FROM prior.artifact_sha256 OR NEW.document_type NOT IN ('new','correction'))) THEN
   RAISE EXCEPTION 'Exact latest internal XML predecessor required';
 END IF;
 s:=NEW.source_snapshot; fullpacket:=s->'original_packet'; packet:=NEW.manifest->'emitted_packet';
 IF NEW.status<>'internal_review_only' OR NEW.request_sha256 IS DISTINCT FROM erp_psp_digest(NEW.request)
   OR NEW.source_sha256 IS DISTINCT FROM erp_psp_digest(s)
   OR NEW.artifact_sha256 IS DISTINCT FROM erp_psp_digest(NEW.manifest)
   OR NEW.xml_sha256 IS DISTINCT FROM encode(sha256(NEW.xml_bytes),'hex')
   OR NEW.request->>'request_key' IS DISTINCT FROM NEW.request_key
   OR (NEW.request->>'report_id')::integer IS DISTINCT FROM NEW.report_id
   OR NEW.request->>'document_type' IS DISTINCT FROM NEW.document_type
   OR (NEW.request->>'previous_artifact_id')::integer IS DISTINCT FROM NEW.previous_artifact_id
   OR s->>'schema' IS DISTINCT FROM 'payroll-regulatory-artifact-source-v1'
   OR s->>'official_generation' IS DISTINCT FROM 'BLOCKED' OR s->'statutory_mapping_approved' IS DISTINCT FROM 'false'::jsonb
   OR NEW.manifest->>'schema' IS DISTINCT FROM 'payroll-internal-xml-artifact-v1'
   OR NEW.manifest->>'official_generation' IS DISTINCT FROM 'BLOCKED'
   OR NEW.manifest->'statutory_mapping_approved' IS DISTINCT FROM 'false'::jsonb
   OR NEW.manifest->'regulator_accepted' IS DISTINCT FROM 'false'::jsonb THEN
   RAISE EXCEPTION 'Internal XML integrity or filing guard mismatch';
 END IF;
 IF (s->>'company_id')::integer IS DISTINCT FROM NEW.company_id OR (s->>'payroll_period_id')::integer IS DISTINCT FROM p.id
   OR s->>'report_kind' IS DISTINCT FROM NEW.report_kind OR s->>'reporting_month' IS DISTINCT FROM to_char(p.start_date,'YYYY-MM')
   OR s#>>'{company,name}' IS DISTINCT FROM co.name OR s#>>'{company,edrpou}' IS DISTINCT FROM co.edrpou
   OR s#>>'{header,company_name}' IS DISTINCT FROM co.name OR s#>>'{header,company_tax_number}' IS DISTINCT FROM co.edrpou
   OR (s#>>'{period,start_date}')::date IS DISTINCT FROM p.start_date OR (s#>>'{period,end_date}')::date IS DISTINCT FROM p.end_date
   OR s#>>'{period,status}' IS DISTINCT FROM 'finalized' THEN
   RAISE EXCEPTION 'Native company/header/period snapshot mismatch';
 END IF;
 FOREACH key IN ARRAY ARRAY['company_id','payroll_period_id','report_id','report_kind','version','document_type',
     'previous_artifact_id','previous_sha256','request_sha256','source_sha256','xml_sha256'] LOOP
   IF NEW.manifest->key IS DISTINCT FROM to_jsonb(NEW)->key THEN RAISE EXCEPTION 'Artifact manifest envelope mismatch'; END IF;
 END LOOP;
 SELECT coalesce(jsonb_agg(c.id ORDER BY c.id),'[]'::jsonb),array_agg(c.id ORDER BY c.id) INTO expected_ids,ids
 FROM payroll_calculations c WHERE c.company_id=NEW.company_id AND c.payroll_period_id=p.id
   AND (c.revision=1 OR EXISTS(SELECT 1 FROM payroll_corrections pc WHERE pc.company_id=c.company_id AND pc.replacement_payroll_calculation_id=c.id))
   AND NOT EXISTS(SELECT 1 FROM payroll_corrections pc WHERE pc.company_id=c.company_id AND pc.original_payroll_calculation_id=c.id);
 SELECT coalesce(jsonb_agg(c.id ORDER BY c.id),'[]'::jsonb) INTO expected_contracts
 FROM employment_contracts c WHERE c.company_id=NEW.company_id AND c.status<>'cancelled'
   AND c.start_date<=p.end_date AND (c.end_date IS NULL OR c.end_date>=p.start_date);
 SELECT coalesce(jsonb_agg(e ORDER BY e),'[]'::jsonb) INTO expected_employees FROM (
   SELECT DISTINCT c.employee_id AS e FROM employment_contracts c WHERE c.company_id=NEW.company_id
     AND c.id IN (SELECT value::integer FROM jsonb_array_elements_text(expected_contracts))) z;
 IF expected_ids='[]'::jsonb OR s->'calculation_ids' IS DISTINCT FROM expected_ids
   OR s->'contract_ids' IS DISTINCT FROM expected_contracts OR s->'employee_ids' IS DISTINCT FROM expected_employees
   OR jsonb_array_length(expected_ids)<>jsonb_array_length(expected_contracts)
   OR (SELECT jsonb_agg(c.employment_contract_id ORDER BY c.employment_contract_id) FROM payroll_calculations c WHERE c.id=ANY(ids) AND c.company_id=NEW.company_id) IS DISTINCT FROM expected_contracts
   OR EXISTS(SELECT 1 FROM employment_contracts c WHERE c.company_id=NEW.company_id
      AND c.id IN (SELECT value::integer FROM jsonb_array_elements_text(expected_contracts))
      AND (c.contract_type<>'standard' OR c.employment_kind IS NULL OR c.employment_kind NOT IN ('primary','internal_secondary','external_secondary')))
   OR (s#>>'{header,employment_count}')::integer IS DISTINCT FROM jsonb_array_length(expected_employees)
   OR s#>>'{header,civil_contract_count}' IS DISTINCT FROM '0' THEN
   RAISE EXCEPTION 'Exact complete native company payroll membership required';
 END IF;
 IF (SELECT jsonb_agg(identity_key::integer ORDER BY identity_key::integer) FROM jsonb_each(NEW.request->'identity_review_ids') AS identity_map(identity_key,review_id)) IS DISTINCT FROM expected_employees THEN
   RAISE EXCEPTION 'Exact independently reviewed employee identity membership required';
 END IF;
 FOR item IN SELECT value FROM jsonb_array_elements(s->'psp_proofs') LOOP
   SELECT decision INTO STRICT native_decision FROM payroll_psp_monthly_decisions WHERE company_id=NEW.company_id AND id=(item->>'decision_id')::integer;
   IF (native_decision#>>'{entitlement,applied}')::numeric=0 THEN expected_codes:='[]'::jsonb;
   ELSE
     IF native_decision->>'mode'<>'AUTHORITATIVE_CLAIM' THEN RAISE EXCEPTION 'Classified authoritative PSP source required'; END IF;
     SELECT value->'categories' INTO STRICT selected_categories FROM jsonb_array_elements(native_decision#>'{entitlement,candidates}')
       WHERE value->>'key'=native_decision#>>'{entitlement,selected_key}' AND value->'applicable'='true'::jsonb;
     SELECT jsonb_agg(code ORDER BY code) INTO expected_codes FROM (
       SELECT DISTINCT CASE value WHEN 'base' THEN '01' WHEN 'children_two_plus' THEN '04'
         WHEN 'single_parent_child' THEN '02' WHEN 'disabled_child' THEN '02' WHEN 'chornobyl_1_2' THEN '02'
         WHEN 'student_no_budget_stipend' THEN '02' WHEN 'disability_i_ii' THEN '02'
         WHEN 'lifelong_human_rights_scholar' THEN '02' WHEN 'combat_abroad' THEN '02'
         WHEN 'highest_awards' THEN '03' WHEN 'wwii_or_disabled_combat_abroad' THEN '03'
         WHEN 'nazi_persecution_or_rehabilitated' THEN '03' WHEN 'forced_removal' THEN '03' WHEN 'leningrad_blockade' THEN '03'
         ELSE NULL END code FROM jsonb_array_elements_text(selected_categories)) codes;
   END IF;
   IF item->'candidate_codes' IS DISTINCT FROM expected_codes
      OR (item->>'benefit_applied')::numeric IS DISTINCT FROM (native_decision#>>'{entitlement,applied}')::numeric THEN
      RAISE EXCEPTION 'PSP candidate codes disagree with retained native category'; END IF;
   IF NOT EXISTS(SELECT 1 FROM payroll_psp_monthly_decisions d WHERE d.company_id=NEW.company_id
     AND d.id=(item->>'decision_id')::integer AND d.employee_id=(item->>'employee_id')::integer AND d.payroll_period_id=p.id
     AND d.decision_sha256=item->>'decision_sha256' AND d.source_scope_sha256=item->>'source_scope_sha256'
     AND d.source_snapshot->'calculation_ids'=item->'calculation_ids'
     AND d.source_scope_sha256=erp_psp_digest(d.source_snapshot) AND d.decision_sha256=erp_psp_digest(d.decision))
     OR item->>'proof_sha256' IS DISTINCT FROM erp_psp_digest(item-'proof_sha256') THEN
       RAISE EXCEPTION 'Retained native PSP source fingerprint mismatch';
   END IF;
 END LOOP;
 IF (SELECT jsonb_agg((value->>'employee_id')::integer ORDER BY (value->>'employee_id')::integer) FROM jsonb_array_elements(s->'psp_proofs')) IS DISTINCT FROM expected_employees THEN
   RAISE EXCEPTION 'Complete unique PSP employee set required';
 END IF;
 FOREACH key IN ARRAY ARRAY['original_packet'] LOOP
   IF fullpacket->>'packet_sha256' IS DISTINCT FROM erp_psp_digest(fullpacket-'packet_sha256')
      OR fullpacket->>'report_type' IS DISTINCT FROM 'original' OR fullpacket->>'official_generation' IS DISTINCT FROM 'BLOCKED'
      OR fullpacket->'statutory_mapping_approved' IS DISTINCT FROM 'false'::jsonb
      OR (fullpacket->>'company_id')::integer IS DISTINCT FROM NEW.company_id
      OR (fullpacket->>'payroll_period_id')::integer IS DISTINCT FROM p.id
      OR fullpacket->>'income_month' IS DISTINCT FROM s->>'reporting_month' THEN
      RAISE EXCEPTION 'Full original source packet integrity mismatch';
   END IF;
 END LOOP;
 SELECT jsonb_agg((value->>'employee_id')::integer ORDER BY (value->>'employee_id')::integer) INTO actualrows
   FROM jsonb_array_elements(fullpacket->'rows') WHERE value->>'role'='financial';
 IF actualrows IS DISTINCT FROM expected_employees THEN RAISE EXCEPTION 'Exactly one financial owner per employee required'; END IF;
 IF jsonb_array_length(fullpacket->'rows')<>(SELECT sum(CASE WHEN value->'candidate_codes'='["02","04"]'::jsonb THEN 2 ELSE 1 END) FROM jsonb_array_elements(s->'psp_proofs')) THEN RAISE EXCEPTION 'Missing or duplicate physical PSP candidate row'; END IF;
 FOR item IN SELECT value FROM jsonb_array_elements(fullpacket->'rows') LOOP
   employee:=(item->>'employee_id')::integer; v:=item->'values';
   SELECT value->'candidate_codes' INTO STRICT expected_codes FROM jsonb_array_elements(s->'psp_proofs') WHERE (value->>'employee_id')::integer=employee;
   IF (item->>'role'='financial' AND v->>'tax_relief_code' IS DISTINCT FROM expected_codes->>0) OR (item->>'role'='additional_relief_candidate' AND expected_codes<>'["02","04"]'::jsonb) THEN RAISE EXCEPTION 'Physical PSP code differs from native candidate proof'; END IF;
   IF NOT EXISTS(SELECT 1 FROM payroll_taxpayer_identity_reviews i JOIN employees e ON e.company_id=i.company_id AND e.id=i.employee_id
      WHERE i.company_id=NEW.company_id AND i.employee_id=employee AND i.id=(NEW.request#>>ARRAY['identity_review_ids',employee::text])::integer
      AND i.tax_number=v->>'taxpayer_identity' AND i.tax_number=e.tax_number AND i.review_status='verified'
      AND i.reviewed_by IS NOT NULL AND i.reviewed_at IS NOT NULL AND i.reviewed_by<>i.created_by
      AND i.valid_from<=p.start_date AND (i.valid_to IS NULL OR i.valid_to>=p.end_date)) THEN
     RAISE EXCEPTION 'Invalid native independently reviewed taxpayer identity';
   END IF;
   IF v->>'income_code' IS DISTINCT FROM '101' THEN RAISE EXCEPTION 'Unsupported internal salary income classification'; END IF;
   IF item->>'role'='financial' THEN
     SELECT sum(sr.gross_amount) INTO expected FROM payroll_statutory_results sr
       JOIN payroll_calculations c ON c.company_id=sr.company_id AND c.id=sr.payroll_calculation_id
       JOIN employment_contracts ec ON ec.company_id=c.company_id AND ec.id=c.employment_contract_id
       WHERE sr.company_id=NEW.company_id AND c.id=ANY(ids) AND ec.employee_id=employee;
     IF (v->>'gross_accrued')::numeric IS DISTINCT FROM expected THEN RAISE EXCEPTION 'Artifact gross differs from statutory sources'; END IF;
     FOREACH tax_component IN ARRAY ARRAY['personal_income_tax','military_levy'] LOOP
       SELECT sum(sl.amount) INTO expected FROM payroll_statutory_result_lines sl
         JOIN payroll_statutory_results sr ON sr.company_id=sl.company_id AND sr.id=sl.payroll_statutory_result_id
         JOIN payroll_calculations c ON c.company_id=sr.company_id AND c.id=sr.payroll_calculation_id
         JOIN employment_contracts ec ON ec.company_id=c.company_id AND ec.id=c.employment_contract_id
         WHERE sl.company_id=NEW.company_id AND c.id=ANY(ids) AND ec.employee_id=employee AND sl.component=tax_component;
       key:=CASE WHEN tax_component='personal_income_tax' THEN 'pit_accrued' ELSE 'levy_accrued' END;
       IF (v->>key)::numeric IS DISTINCT FROM expected THEN RAISE EXCEPTION 'Artifact tax differs from native statutory component'; END IF;
     END LOOP;
     IF (v->>'gross_paid')::numeric IS DISTINCT FROM (s#>>ARRAY['paid_income','totals',employee::text])::numeric THEN
       RAISE EXCEPTION 'Artifact gross-paid differs from native payment witness';
     END IF;
   ELSIF item->>'role'='additional_relief_candidate' THEN
     IF v IS DISTINCT FROM jsonb_build_object('taxpayer_identity',v->>'taxpayer_identity','income_code','101','tax_relief_code','04') THEN
       RAISE EXCEPTION 'Additional PSP candidate must have no duplicated financial cells';
     END IF;
   ELSE RAISE EXCEPTION 'Unknown artifact row role'; END IF;
 END LOOP;
 IF packet->>'packet_sha256' IS DISTINCT FROM erp_psp_digest(packet-'packet_sha256')
   OR packet->>'official_generation' IS DISTINCT FROM 'BLOCKED' OR packet->'statutory_mapping_approved' IS DISTINCT FROM 'false'::jsonb
   OR packet->>'report_type' IS DISTINCT FROM NEW.document_type THEN RAISE EXCEPTION 'Emitted packet integrity mismatch'; END IF;
 IF prior.id IS NULL THEN
   IF packet IS DISTINCT FROM fullpacket THEN RAISE EXCEPTION 'Original emitted packet must equal full sources'; END IF;
 ELSE
   FOR employee IN SELECT DISTINCT (value->>'employee_id')::integer FROM jsonb_array_elements(
     (prior.source_snapshot#>'{original_packet,rows}') || (fullpacket->'rows')) ORDER BY 1 LOOP
     SELECT coalesce(jsonb_agg(value ORDER BY ord),'[]'::jsonb) INTO oldrows FROM jsonb_array_elements(prior.source_snapshot#>'{original_packet,rows}') WITH ORDINALITY t(value,ord) WHERE (value->>'employee_id')::integer=employee;
     SELECT coalesce(jsonb_agg(value ORDER BY ord),'[]'::jsonb) INTO newrows FROM jsonb_array_elements(fullpacket->'rows') WITH ORDINALITY t(value,ord) WHERE (value->>'employee_id')::integer=employee;
     IF (SELECT jsonb_agg(value->'values') FROM jsonb_array_elements(oldrows)) IS DISTINCT FROM (SELECT jsonb_agg(value->'values') FROM jsonb_array_elements(newrows)) THEN
       FOR x IN SELECT value FROM jsonb_array_elements(oldrows) LOOP wantedrows:=wantedrows||jsonb_build_array(jsonb_build_object('employee_id',employee,'role',x->>'role','values',(x->'values')||jsonb_build_object('correction_marker',1))); END LOOP;
       FOR x IN SELECT value FROM jsonb_array_elements(newrows) LOOP wantedrows:=wantedrows||jsonb_build_array(jsonb_build_object('employee_id',employee,'role',x->>'role','values',(x->'values')||jsonb_build_object('correction_marker',0))); END LOOP;
     END IF;
   END LOOP;
   SELECT jsonb_agg(jsonb_build_object('employee_id',value->'employee_id','role',value->>'role','values',value->'values') ORDER BY ord) INTO actualrows FROM jsonb_array_elements(packet->'rows') WITH ORDINALITY t(value,ord);
   IF wantedrows='[]'::jsonb OR actualrows IS DISTINCT FROM wantedrows THEN RAISE EXCEPTION 'Correction must contain exact retained old and current changed rows'; END IF;
 END IF;
 PERFORM erp_regxml_financial(s,NEW.company_id,p.id);
 h:=convert_from(NEW.xml_bytes,'UTF8');
 IF h ~* '<![[:space:]]*(DOCTYPE|ENTITY)' THEN RAISE EXCEPTION 'Internal XML cannot contain external declarations'; END IF;
 doc:=xmlparse(document h);
 IF erp_regxml_cell(doc,'DECLARHEAD','TIN',NULL) IS DISTINCT FROM co.edrpou
   OR erp_regxml_cell(doc,'DECLARBODY','HTIN',NULL) IS DISTINCT FROM co.edrpou
   OR erp_regxml_cell(doc,'DECLARHEAD','PERIOD_MONTH',NULL) IS DISTINCT FROM p.month::text
   OR erp_regxml_cell(doc,'DECLARHEAD','PERIOD_YEAR',NULL) IS DISTINCT FROM p.year::text
   OR erp_regxml_cell(doc,'DECLARHEAD','C_DOC_SUB',NULL) IS DISTINCT FROM '104'
   OR erp_regxml_cell(doc,'DECLARHEAD','C_DOC_VER',NULL) IS DISTINCT FROM '11'
   OR erp_regxml_cell(doc,'DECLARHEAD','C_DOC_STAN',NULL) IS DISTINCT FROM (CASE NEW.document_type WHEN 'original' THEN '1' WHEN 'new' THEN '2' ELSE '3' END) THEN
   RAISE EXCEPTION 'XML document identity or type differs from source envelope';
 END IF;
 FOR key,tag IN SELECT * FROM (VALUES ('company_name','HNAME'),('company_tax_number','HTIN'),('director_identity','HKBOS'),('director_name','HBOS'),('accountant_identity','HKBUH'),('accountant_name','HBUH'),('territorial_code','HKATOTTG'),('employment_count','R00G01I'),('civil_contract_count','R00G02I'),('report_number','HNUM')) q(k,t) LOOP
   IF erp_regxml_cell(doc,'DECLARBODY',tag,NULL) IS DISTINCT FROM coalesce(s->'header'->>key,'') THEN RAISE EXCEPTION 'XML header differs from retained declaration'; END IF;
 END LOOP;
 IF erp_regxml_cell(doc,'DECLARHEAD','C_STI_ORIG',NULL) IS DISTINCT FROM NEW.request->>'tax_office_code'
  OR erp_regxml_cell(doc,'DECLARBODY','HFILL',NULL) IS DISTINCT FROM to_char((NEW.request#>>'{header,filing_date}')::date,'DDMMYYYY')
  OR (NEW.request#>>'{header,filing_date}')::date<p.end_date
  OR NEW.manifest#>>'{render,document_sha256}' IS DISTINCT FROM NEW.xml_sha256 THEN RAISE EXCEPTION 'Retained header/date/document hash mismatch'; END IF;
 n:=0;
 FOR item IN SELECT value FROM jsonb_array_elements(packet->'rows') LOOP
   n:=n+1; v:=item->'values';
   FOR key,tag IN SELECT * FROM (VALUES
     ('taxpayer_identity','T1RXXXXG02'),('gross_accrued','T1RXXXXG03A'),('gross_paid','T1RXXXXG03'),
     ('pit_accrued','T1RXXXXG04A'),('pit_remitted','T1RXXXXG04'),('levy_accrued','T1RXXXXG5A'),('levy_remitted','T1RXXXXG5'),
     ('income_code','T1RXXXXG05'),('tax_relief_code','T1RXXXXG08'),('correction_marker','T1RXXXXG09')) q(k,t) LOOP
     h:=erp_regxml_cell(doc,'DECLARBODY',tag,n);
     IF h IS DISTINCT FROM coalesce(v->>key,'') THEN RAISE EXCEPTION 'XML physical row differs from source projection: %',key; END IF;
   END LOOP;
   FOR key,tag IN SELECT * FROM (VALUES ('hire_date','T1RXXXXG06D'),('termination_date','T1RXXXXG07D')) q(k,t) LOOP
     IF erp_regxml_cell(doc,'DECLARBODY',tag,n) IS DISTINCT FROM coalesce(to_char((v->>key)::date,'DDMMYYYY'),'') THEN RAISE EXCEPTION 'XML employment date differs from native projection'; END IF;
   END LOOP;
 END LOOP;
 IF (xpath('count(/DECLAR/DECLARBODY/T1RXXXXG02)',doc))[1]::text::numeric<>n
    OR n IS DISTINCT FROM (NEW.manifest#>>'{render,row_count}')::integer THEN RAISE EXCEPTION 'XML row membership mismatch'; END IF;
 -- Verify emitted physical totals independently from signed correction deltas.
 FOR key,tag IN SELECT * FROM (VALUES ('gross_accrued','R01G03A'),('gross_paid','R01G03'),
   ('pit_accrued','R01G04A'),('pit_remitted','R01G04'),('levy_accrued','R01G5A'),('levy_remitted','R01G5')) q(k,t) LOOP
   SELECT sum((value->'values'->>key)::numeric) INTO expected FROM jsonb_array_elements(packet->'rows');
   IF (erp_regxml_cell(doc,'DECLARBODY',tag,NULL))::numeric IS DISTINCT FROM expected THEN
     RAISE EXCEPTION 'XML physical total differs from its emitted rows'; END IF;
   SELECT sum((value->'values'->>key)::numeric * CASE WHEN value#>>'{values,correction_marker}'='1' THEN -1 ELSE 1 END)
     INTO expected FROM jsonb_array_elements(packet->'rows');
   IF (packet->'source_totals'->>key)::numeric IS DISTINCT FROM expected THEN
     RAISE EXCEPTION 'Signed report correction does not reconcile'; END IF;
   SELECT sum((value->'values'->>key)::numeric) INTO expected FROM jsonb_array_elements(fullpacket->'rows');
   IF (fullpacket->'source_totals'->>key)::numeric IS DISTINCT FROM expected THEN
     RAISE EXCEPTION 'Full original source packet totals do not reconcile'; END IF;
 END LOOP;
 RETURN NEW;
END $$
'''


def upgrade():
    op.create_table('payroll_regulatory_artifacts',
        sa.Column('id',sa.Integer(),primary_key=True),sa.Column('company_id',sa.Integer(),nullable=False),
        sa.Column('payroll_period_id',sa.Integer(),nullable=False),sa.Column('report_id',sa.Integer(),nullable=False),
        sa.Column('report_kind',sa.String(16),nullable=False),sa.Column('version',sa.Integer(),nullable=False),
        sa.Column('document_type',sa.String(16),nullable=False),sa.Column('previous_artifact_id',sa.Integer()),
        sa.Column('previous_sha256',sa.String(64)),sa.Column('request_key',sa.String(120),nullable=False),
        sa.Column('request',postgresql.JSONB(),nullable=False),sa.Column('request_sha256',sa.String(64),nullable=False),
        sa.Column('source_snapshot',postgresql.JSONB(),nullable=False),sa.Column('source_sha256',sa.String(64),nullable=False),
        sa.Column('manifest',postgresql.JSONB(),nullable=False),sa.Column('artifact_sha256',sa.String(64),nullable=False),
        sa.Column('xml_bytes',sa.LargeBinary(),nullable=False),sa.Column('xml_sha256',sa.String(64),nullable=False),
        sa.Column('status',sa.String(32),nullable=False,server_default='internal_review_only'),
        sa.Column('created_by',sa.Integer(),sa.ForeignKey('users.id',ondelete='RESTRICT'),nullable=False),
        sa.Column('created_at',sa.DateTime(timezone=True),nullable=False,server_default=sa.func.now()),
        sa.UniqueConstraint('company_id','id',name='uq_regxml_company_id'),
        sa.UniqueConstraint('company_id','payroll_period_id','report_kind','version',name='uq_regxml_version'),
        sa.UniqueConstraint('company_id','payroll_period_id','report_kind','request_key',name='uq_regxml_request'),
        sa.UniqueConstraint('company_id','report_id',name='uq_regxml_report'),
        sa.ForeignKeyConstraint(['company_id','payroll_period_id'],['payroll_periods.company_id','payroll_periods.id'],name='fk_regxml_period',ondelete='RESTRICT'),
        sa.ForeignKeyConstraint(['company_id','report_id'],['payroll_regulatory_reports.company_id','payroll_regulatory_reports.id'],name='fk_regxml_report',ondelete='RESTRICT'),
        sa.ForeignKeyConstraint(['company_id','previous_artifact_id'],['payroll_regulatory_artifacts.company_id','payroll_regulatory_artifacts.id'],name='fk_regxml_previous',ondelete='RESTRICT'),
        sa.CheckConstraint("report_kind = '4df'",name='ck_regxml_form'),
        sa.CheckConstraint("status = 'internal_review_only'",name='ck_regxml_internal'),
        sa.CheckConstraint("document_type IN ('original','new','correction')",name='ck_regxml_type'),
        sa.CheckConstraint("length(request_key) BETWEEN 8 AND 120 AND version > 0",name='ck_regxml_version_request'),
        sa.CheckConstraint("octet_length(xml_bytes) BETWEEN 1 AND 20971520",name='ck_regxml_size'),
        sa.CheckConstraint("request_sha256 ~ '^[0-9a-f]{64}$' AND source_sha256 ~ '^[0-9a-f]{64}$' AND artifact_sha256 ~ '^[0-9a-f]{64}$' AND xml_sha256 ~ '^[0-9a-f]{64}$'",name='ck_regxml_hashes'),
        sa.CheckConstraint("(version=1 AND document_type='original' AND previous_artifact_id IS NULL AND previous_sha256 IS NULL) OR (version>1 AND document_type IN ('new','correction') AND previous_artifact_id IS NOT NULL AND previous_sha256 ~ '^[0-9a-f]{64}$')",name='ck_regxml_chain'))
    op.execute(IMMUTABLE)
    op.execute(XML_CELL)
    op.execute(PAID_MONTH)
    op.execute(FINANCIAL_GUARD)
    op.execute(INSERT_GUARD)
    op.execute('CREATE TRIGGER trg_regxml_insert BEFORE INSERT ON payroll_regulatory_artifacts FOR EACH ROW EXECUTE FUNCTION erp_regxml_insert()')
    op.execute('CREATE TRIGGER trg_regxml_immutable BEFORE UPDATE OR DELETE ON payroll_regulatory_artifacts FOR EACH ROW EXECUTE FUNCTION erp_regxml_immutable()')
    op.execute('REVOKE ALL ON TABLE payroll_regulatory_artifacts FROM PUBLIC')
    op.execute('REVOKE UPDATE, DELETE, TRUNCATE, REFERENCES, TRIGGER ON TABLE payroll_regulatory_artifacts FROM erp_user')
    op.execute('GRANT SELECT, INSERT ON TABLE payroll_regulatory_artifacts TO erp_user')
    op.execute('GRANT USAGE, SELECT ON SEQUENCE payroll_regulatory_artifacts_id_seq TO erp_user')


def downgrade():
    op.execute("DO $$ BEGIN IF EXISTS(SELECT 1 FROM payroll_regulatory_artifacts) THEN RAISE EXCEPTION 'Retained internal XML history blocks downgrade'; END IF; END $$")
    op.drop_table('payroll_regulatory_artifacts')
    op.execute('DROP FUNCTION erp_regxml_insert()')
    op.execute('DROP FUNCTION erp_regxml_immutable()')
    op.execute('DROP FUNCTION erp_regxml_financial(jsonb,integer,integer)')
    op.execute('DROP FUNCTION erp_regxml_paid_month(jsonb)')
    op.execute('DROP FUNCTION erp_regxml_cell(xml,text,text,integer)')

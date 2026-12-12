"""Bind collections from another earning to a complete reviewed PIT batch."""
from alembic import op

revision = 'p13recbatch261212'
down_revision = 'p13persfact261208'
branch_labels = None
depends_on = None

_BEFORE = r"""CREATE OR REPLACE FUNCTION erp_pspr_paid_source_check(e payroll_psp_recovery_events) RETURNS void LANGUAGE plpgsql AS $$
DECLARE s jsonb:=e.source_snapshot->'income';p jsonb:=e.source_snapshot->'paid_income';c payroll_psp_recovery_cases%ROWTYPE;
 r payroll_psp_recovery_reviews%ROWTYPE; calc payroll_calculations%ROWTYPE; rec payroll_paid_income%ROWTYPE; old_event payroll_psp_recovery_events%ROWTYPE;
 old_line payroll_calculation_lines%ROWTYPE; new_line payroll_calculation_lines%ROWTYPE; target jsonb; member jsonb; revision jsonb;
 line jsonb; row jsonb; prev jsonb; component jsonb; proof jsonb; expected jsonb; allocation jsonb; old_body jsonb; mapping jsonb;
 original_id integer; ids integer[]; target_count integer:=0; idx integer:=0; old_id integer; same_income boolean;
 gross numeric; pit numeric; levy numeric; restored numeric; pg numeric:=0; pp numeric:=0; pl numeric:=0; own numeric; foreign_principal numeric;
 remaining_gross numeric; remaining_pit numeric; remaining_levy numeric; cash numeric; net numeric; amount numeric; source_key text;
BEGIN
 IF p IS NULL OR p->>'schema' IS DISTINCT FROM 'psp-recovery-paid-source-v1' OR jsonb_typeof(p->'previous_sources') IS DISTINCT FROM 'array'
 OR jsonb_typeof(p->'previous_allocations') IS DISTINCT FROM 'array' THEN PERFORM erp_pspr_fail('Actual residual paid-income proof required before recovery collection');END IF;
 SELECT * INTO c FROM payroll_psp_recovery_cases WHERE company_id=e.company_id AND id=e.case_id;
 SELECT * INTO r FROM payroll_psp_recovery_reviews WHERE company_id=e.company_id AND case_id=e.case_id;
 SELECT * INTO calc FROM payroll_calculations WHERE company_id=e.company_id AND id=e.income_calculation_id;
 WITH RECURSIVE chain(id,path) AS (SELECT calc.id,ARRAY[calc.id] UNION ALL SELECT rev.original_calculation_id,path||rev.original_calculation_id FROM chain t JOIN payroll_sick_payroll_revisions rev ON rev.company_id=e.company_id AND rev.replacement_calculation_id=t.id WHERE NOT rev.original_calculation_id=ANY(path)) SELECT array_agg(id ORDER BY cardinality(path)) INTO ids FROM chain;
 FOR member IN SELECT value FROM jsonb_array_elements(c.source_snapshot->'members') LOOP
  FOR revision IN SELECT value FROM jsonb_array_elements(member->'revisions') LOOP
   amount:=(revision#>>'{replacement_financial,personal_income_tax}')::numeric-(revision#>>'{original_financial,personal_income_tax}')::numeric;
   IF amount=0 THEN CONTINUE;END IF;target_count:=target_count+1;
   same_income:=(revision->>'replacement_calculation_id')::integer=ANY(ids);
   IF amount<>c.principal_amount OR amount<=0 THEN PERFORM erp_pspr_fail('Multi-target recovery requires reviewed native principal attribution');END IF;
   target:=jsonb_build_object('case_id',c.id,'review_id',r.id,'revision_id',(revision->>'id')::integer,
    'original_calculation_id',(revision->>'original_calculation_id')::integer,'replacement_calculation_id',(revision->>'replacement_calculation_id')::integer,
    'payroll_period_id',(member#>>'{request,payroll_period_id}')::integer,'principal_assessed',erp_pspr_money(amount),
    'actual_withholding_evidence_ids',c.payload->'actual_withholding_evidence_ids','same_income',same_income);
  END LOOP;
 END LOOP;
 IF target_count<>1 OR p->'debt_target' IS DISTINCT FROM target OR p->'financial_lineage_ids' IS DISTINCT FROM to_jsonb(ids)
 OR (p->>'company_id')::integer IS DISTINCT FROM e.company_id OR (p->>'employee_id')::integer IS DISTINCT FROM e.employee_id
 OR (p->>'calculation_id')::integer IS DISTINCT FROM calc.id OR (p->>'payroll_period_id')::integer IS DISTINCT FROM calc.payroll_period_id
 OR p->>'accrual_month' IS DISTINCT FROM (SELECT to_char(start_date,'YYYY-MM') FROM payroll_periods WHERE company_id=e.company_id AND id=calc.payroll_period_id)
 THEN PERFORM erp_pspr_fail('Recovery paid source must identify the exact original earning debt');END IF;
 gross:=calc.gross_amount;
 SELECT coalesce(sum((value->>'amount')::numeric) FILTER(WHERE value->>'component'='personal_income_tax'),0),coalesce(sum((value->>'amount')::numeric) FILTER(WHERE value->>'component'='military_levy'),0) INTO pit,levy FROM jsonb_array_elements(s->'tax_lines');
 SELECT coalesce(sum((value->>'allocated_principal')::numeric),0) INTO restored FROM jsonb_array_elements(s->'recognition');
 expected:=jsonb_build_object('gross',erp_pspr_money(gross),'pit',erp_pspr_money(pit),'levy',erp_pspr_money(levy),'reclassified_principal',erp_pspr_money(restored));
 IF p->'monthly_source' IS DISTINCT FROM expected OR restored<0 OR restored>pit THEN PERFORM erp_pspr_fail('Actual reviewed earning reclassification differs from paid-source baseline');END IF;
 -- Complete settlement inventory was checked by erp_pspr_income_check. Consume
 -- exactly active records, preserving their immutable native allocation.
 FOR row IN SELECT value FROM jsonb_array_elements(s->'settlements') WHERE (value->>'active')::boolean LOOP
  IF row->>'kind'<>'payment' THEN PERFORM erp_pspr_fail('Prior advance requires coordinated native recovery allocation');END IF;
  IF row#>>'{journal,status}' IS DISTINCT FROM 'posted' THEN PERFORM erp_pspr_fail('Unposted reservation has no actual paid gross/tax allocation');END IF;
  prev:=p->'previous_sources'->idx;source_key:='payment:'||(row#>>'{row,id}');
  SELECT * INTO rec FROM payroll_paid_income WHERE company_id=e.company_id AND payroll_disbursement_id=(row#>>'{row,id}')::integer;
  IF rec.id IS NULL OR prev->>'kind' IS DISTINCT FROM 'payment' OR prev->>'source_key' IS DISTINCT FROM source_key
   OR (prev->>'payment_id')::integer IS DISTINCT FROM rec.payroll_disbursement_id
   OR to_jsonb(rec) IS DISTINCT FROM to_jsonb(jsonb_populate_record(NULL::payroll_paid_income,prev->'paid_income_record'))
   OR (SELECT count(*) FROM jsonb_object_keys(prev->'paid_income_record'))<>(SELECT count(*) FROM jsonb_object_keys(to_jsonb(rec)))
   THEN PERFORM erp_pspr_fail('Actual prior paid-income source cannot be omitted or substituted');END IF;
  old_body:=erp_pspr_old_paid_record(rec);allocation:=old_body->'allocation';original_id:=(old_body->>'calculation_id')::integer;
  IF original_id<> (prev->>'original_calculation_id')::integer OR NOT original_id=ANY(ids) THEN PERFORM erp_pspr_fail('Prior payment is outside exact earning revision lineage');END IF;
  component:=p#>ARRAY['component_evidence','body','previous',idx::text];
  IF component->>'settlement_id' IS DISTINCT FROM source_key OR jsonb_array_length(component->'slices')<>jsonb_array_length(old_body#>'{component_evidence,body,slices}')
   OR jsonb_array_length(prev->'lineage')<>jsonb_array_length(component->'slices') THEN PERFORM erp_pspr_fail('Exact previous component remapping required');END IF;
  FOR line,old_id IN SELECT value,(ordinality-1)::integer FROM jsonb_array_elements(old_body#>'{component_evidence,body,slices}') WITH ORDINALITY LOOP
   SELECT * INTO old_line FROM payroll_calculation_lines WHERE company_id=e.company_id AND payroll_calculation_id=original_id AND id=(line->>'calculation_line_id')::integer;
   SELECT * INTO new_line FROM payroll_calculation_lines WHERE company_id=e.company_id AND payroll_calculation_id=calc.id AND line_no=old_line.line_no;
   IF old_line.id IS NULL OR new_line.id IS NULL OR (to_jsonb(old_line)-ARRAY['id','company_id','payroll_calculation_id','created_at']) IS DISTINCT FROM (to_jsonb(new_line)-ARRAY['id','company_id','payroll_calculation_id','created_at']) THEN PERFORM erp_pspr_fail('Changed earning source needs coordinated paid-component allocation');END IF;
   mapping:=jsonb_build_object('original_line_id',old_line.id,'current_line_id',new_line.id,'line_no',new_line.line_no,'original_calculation_id',original_id,'current_calculation_id',calc.id);
   IF prev->'lineage'->old_id IS DISTINCT FROM mapping OR component->'slices'->old_id IS DISTINCT FROM line||jsonb_build_object('calculation_id',calc.id,'calculation_line_id',new_line.id) THEN PERFORM erp_pspr_fail('Prior actual earning source remapping mismatch');END IF;
  END LOOP;
  expected:=jsonb_build_object('source_key',source_key,'allocation',allocation);
  IF p->'previous_allocations'->idx IS DISTINCT FROM expected THEN PERFORM erp_pspr_fail('Prior paid allocation differs from native record');END IF;
  pg:=pg+(allocation->>'gross')::numeric;pp:=pp+(allocation->>'pit')::numeric;pl:=pl+(allocation->>'levy')::numeric;idx:=idx+1;
 END LOOP;
 FOR row IN SELECT value FROM jsonb_array_elements(s->'recovery_events') ev WHERE value->>'kind'='withholding' AND value->>'disbursement_id' IS NULL
 AND NOT EXISTS(SELECT 1 FROM jsonb_array_elements(s->'recovery_events') rev WHERE rev.value->>'reverses_id'=ev.value->>'id') LOOP
  SELECT * INTO old_event FROM payroll_psp_recovery_events WHERE company_id=e.company_id AND id=(row->>'id')::integer;
  -- Any zero-cash residual consumes the complete earning pool. Further source
  -- recovery requires a genuine new earning, never recycling this old gross.
  PERFORM erp_pspr_fail('A zero-cash final earning settlement cannot be reused as available gross');
 END LOOP;
 IF jsonb_array_length(p->'previous_sources')<>idx OR jsonb_array_length(p->'previous_allocations')<>idx OR jsonb_array_length(p#>'{component_evidence,body,previous}')<>idx THEN PERFORM erp_pspr_fail('Extra, duplicate or omitted paid-income source');END IF;
 remaining_gross:=gross-pg;remaining_pit:=pit-restored-pp;remaining_levy:=levy-pl;cash:=(e.source_snapshot#>>'{plan,cash_after}')::numeric;
 own:=CASE WHEN same_income THEN e.principal_amount ELSE 0 END;foreign_principal:=e.principal_amount-own;
 net:=cash+e.penalty_amount+foreign_principal;
 IF least(remaining_gross,remaining_pit,remaining_levy,cash)<0 OR (same_income AND own>restored)
 OR remaining_gross<>remaining_pit+own+remaining_levy+net THEN PERFORM erp_pspr_fail('Residual gross, actual tax and cash/noncash settlement do not reconcile');END IF;
 expected:=jsonb_build_object('allocation',jsonb_build_object('gross',erp_pspr_money(remaining_gross),'pit',erp_pspr_money(remaining_pit+own),'levy',erp_pspr_money(remaining_levy),'net',erp_pspr_money(net)),
 'baseline_pit_attribution',erp_pspr_money(remaining_pit),'settlement',jsonb_build_object('cash',erp_pspr_money(cash),'ordinary_withheld','0.00','recovery_same_income_principal',erp_pspr_money(own),
 'recovery_other_income_principal',erp_pspr_money(foreign_principal),'recovery_penalty',erp_pspr_money(e.penalty_amount)),'tax_remittance_inferred',false);
 IF p->'result' IS DISTINCT FROM expected OR p->'component_evidence' IS DISTINCT FROM erp_pspr_salary_components(e.company_id,calc.id,p#>'{component_evidence,body,previous}',remaining_gross)
 OR (SELECT count(*) FROM jsonb_object_keys(p))<>13 THEN PERFORM erp_pspr_fail('Recovery paid gross/tax proof differs from actual earning and debt sources');END IF;
END$$;"""

_AFTER = r"""CREATE OR REPLACE FUNCTION erp_pspr_paid_source_check(e payroll_psp_recovery_events) RETURNS void LANGUAGE plpgsql AS $$
DECLARE batch_targets jsonb:='[]'; batch_principal numeric:=0; includes_current boolean:=false;
 s jsonb:=e.source_snapshot->'income';p jsonb:=e.source_snapshot->'paid_income';c payroll_psp_recovery_cases%ROWTYPE;
 r payroll_psp_recovery_reviews%ROWTYPE; calc payroll_calculations%ROWTYPE; rec payroll_paid_income%ROWTYPE; old_event payroll_psp_recovery_events%ROWTYPE;
 old_line payroll_calculation_lines%ROWTYPE; new_line payroll_calculation_lines%ROWTYPE; target jsonb; member jsonb; revision jsonb;
 line jsonb; row jsonb; prev jsonb; component jsonb; proof jsonb; expected jsonb; allocation jsonb; old_body jsonb; mapping jsonb;
 original_id integer; ids integer[]; target_count integer:=0; idx integer:=0; old_id integer; same_income boolean;
 gross numeric; pit numeric; levy numeric; restored numeric; pg numeric:=0; pp numeric:=0; pl numeric:=0; own numeric; foreign_principal numeric;
 remaining_gross numeric; remaining_pit numeric; remaining_levy numeric; cash numeric; net numeric; amount numeric; source_key text;
BEGIN
 IF p IS NULL OR p->>'schema' IS DISTINCT FROM 'psp-recovery-paid-source-v1' OR jsonb_typeof(p->'previous_sources') IS DISTINCT FROM 'array'
 OR jsonb_typeof(p->'previous_allocations') IS DISTINCT FROM 'array' THEN PERFORM erp_pspr_fail('Actual residual paid-income proof required before recovery collection');END IF;
 SELECT * INTO c FROM payroll_psp_recovery_cases WHERE company_id=e.company_id AND id=e.case_id;
 SELECT * INTO r FROM payroll_psp_recovery_reviews WHERE company_id=e.company_id AND case_id=e.case_id;
 SELECT * INTO calc FROM payroll_calculations WHERE company_id=e.company_id AND id=e.income_calculation_id;
 WITH RECURSIVE chain(id,path) AS (SELECT calc.id,ARRAY[calc.id] UNION ALL SELECT rev.original_calculation_id,path||rev.original_calculation_id FROM chain t JOIN payroll_sick_payroll_revisions rev ON rev.company_id=e.company_id AND rev.replacement_calculation_id=t.id WHERE NOT rev.original_calculation_id=ANY(path)) SELECT array_agg(id ORDER BY cardinality(path)) INTO ids FROM chain;
 FOR member IN SELECT value FROM jsonb_array_elements(c.source_snapshot->'members') LOOP
  FOR revision IN SELECT value FROM jsonb_array_elements(member->'revisions') LOOP
   amount:=(revision#>>'{replacement_financial,personal_income_tax}')::numeric-(revision#>>'{original_financial,personal_income_tax}')::numeric;
   IF amount=0 THEN CONTINUE;END IF;
   IF EXISTS(SELECT 1 FROM jsonb_array_elements(batch_targets) AS prior_target
             WHERE prior_target->>'revision_id'=revision->>'id') THEN
    PERFORM erp_pspr_fail('Duplicate reviewed revision in recovery batch');
   END IF;
   target_count:=target_count+1;
   batch_principal:=batch_principal+amount;
   same_income:=(revision->>'replacement_calculation_id')::integer=ANY(ids);
   includes_current:=includes_current OR same_income;
   target:=jsonb_build_object('revision_id',(revision->>'id')::integer,
    'original_calculation_id',(revision->>'original_calculation_id')::integer,
    'replacement_calculation_id',(revision->>'replacement_calculation_id')::integer,
    'payroll_period_id',(member#>>'{request,payroll_period_id}')::integer,
    'principal_assessed',erp_pspr_money(amount),'same_income',same_income);
   batch_targets:=batch_targets||jsonb_build_array(target);
  END LOOP;
 END LOOP;
 IF target_count>1 THEN
  IF includes_current THEN
   PERFORM erp_pspr_fail('Collection from a corrected earning requires reviewed multi-target attribution');
  END IF;
  target:=jsonb_build_object('scope','other_earnings_batch_v1','revisions',batch_targets,
   'principal_assessed',erp_pspr_money(batch_principal),'same_income',false);
 END IF;
 target:=target||jsonb_build_object('case_id',c.id,'review_id',r.id,
          'actual_withholding_evidence_ids',c.payload->'actual_withholding_evidence_ids');
 IF target_count=0 OR batch_principal IS DISTINCT FROM c.principal_amount OR batch_principal<=0
 OR p->'debt_target' IS DISTINCT FROM target OR p->'financial_lineage_ids' IS DISTINCT FROM to_jsonb(ids)
 OR (p->>'company_id')::integer IS DISTINCT FROM e.company_id OR (p->>'employee_id')::integer IS DISTINCT FROM e.employee_id
 OR (p->>'calculation_id')::integer IS DISTINCT FROM calc.id OR (p->>'payroll_period_id')::integer IS DISTINCT FROM calc.payroll_period_id
 OR p->>'accrual_month' IS DISTINCT FROM (SELECT to_char(start_date,'YYYY-MM') FROM payroll_periods WHERE company_id=e.company_id AND id=calc.payroll_period_id)
 THEN PERFORM erp_pspr_fail('Recovery paid source must identify the exact original earning debt');END IF;
 gross:=calc.gross_amount;
 SELECT coalesce(sum((value->>'amount')::numeric) FILTER(WHERE value->>'component'='personal_income_tax'),0),coalesce(sum((value->>'amount')::numeric) FILTER(WHERE value->>'component'='military_levy'),0) INTO pit,levy FROM jsonb_array_elements(s->'tax_lines');
 SELECT coalesce(sum((value->>'allocated_principal')::numeric),0) INTO restored FROM jsonb_array_elements(s->'recognition');
 expected:=jsonb_build_object('gross',erp_pspr_money(gross),'pit',erp_pspr_money(pit),'levy',erp_pspr_money(levy),'reclassified_principal',erp_pspr_money(restored));
 IF p->'monthly_source' IS DISTINCT FROM expected OR restored<0 OR restored>pit THEN PERFORM erp_pspr_fail('Actual reviewed earning reclassification differs from paid-source baseline');END IF;
 -- Complete settlement inventory was checked by erp_pspr_income_check. Consume
 -- exactly active records, preserving their immutable native allocation.
 FOR row IN SELECT value FROM jsonb_array_elements(s->'settlements') WHERE (value->>'active')::boolean LOOP
  IF row->>'kind'<>'payment' THEN PERFORM erp_pspr_fail('Prior advance requires coordinated native recovery allocation');END IF;
  IF row#>>'{journal,status}' IS DISTINCT FROM 'posted' THEN PERFORM erp_pspr_fail('Unposted reservation has no actual paid gross/tax allocation');END IF;
  prev:=p->'previous_sources'->idx;source_key:='payment:'||(row#>>'{row,id}');
  SELECT * INTO rec FROM payroll_paid_income WHERE company_id=e.company_id AND payroll_disbursement_id=(row#>>'{row,id}')::integer;
  IF rec.id IS NULL OR prev->>'kind' IS DISTINCT FROM 'payment' OR prev->>'source_key' IS DISTINCT FROM source_key
   OR (prev->>'payment_id')::integer IS DISTINCT FROM rec.payroll_disbursement_id
   OR to_jsonb(rec) IS DISTINCT FROM to_jsonb(jsonb_populate_record(NULL::payroll_paid_income,prev->'paid_income_record'))
   OR (SELECT count(*) FROM jsonb_object_keys(prev->'paid_income_record'))<>(SELECT count(*) FROM jsonb_object_keys(to_jsonb(rec)))
   THEN PERFORM erp_pspr_fail('Actual prior paid-income source cannot be omitted or substituted');END IF;
  old_body:=erp_pspr_old_paid_record(rec);allocation:=old_body->'allocation';original_id:=(old_body->>'calculation_id')::integer;
  IF original_id<> (prev->>'original_calculation_id')::integer OR NOT original_id=ANY(ids) THEN PERFORM erp_pspr_fail('Prior payment is outside exact earning revision lineage');END IF;
  component:=p#>ARRAY['component_evidence','body','previous',idx::text];
  IF component->>'settlement_id' IS DISTINCT FROM source_key OR jsonb_array_length(component->'slices')<>jsonb_array_length(old_body#>'{component_evidence,body,slices}')
   OR jsonb_array_length(prev->'lineage')<>jsonb_array_length(component->'slices') THEN PERFORM erp_pspr_fail('Exact previous component remapping required');END IF;
  FOR line,old_id IN SELECT value,(ordinality-1)::integer FROM jsonb_array_elements(old_body#>'{component_evidence,body,slices}') WITH ORDINALITY LOOP
   SELECT * INTO old_line FROM payroll_calculation_lines WHERE company_id=e.company_id AND payroll_calculation_id=original_id AND id=(line->>'calculation_line_id')::integer;
   SELECT * INTO new_line FROM payroll_calculation_lines WHERE company_id=e.company_id AND payroll_calculation_id=calc.id AND line_no=old_line.line_no;
   IF old_line.id IS NULL OR new_line.id IS NULL OR (to_jsonb(old_line)-ARRAY['id','company_id','payroll_calculation_id','created_at']) IS DISTINCT FROM (to_jsonb(new_line)-ARRAY['id','company_id','payroll_calculation_id','created_at']) THEN PERFORM erp_pspr_fail('Changed earning source needs coordinated paid-component allocation');END IF;
   mapping:=jsonb_build_object('original_line_id',old_line.id,'current_line_id',new_line.id,'line_no',new_line.line_no,'original_calculation_id',original_id,'current_calculation_id',calc.id);
   IF prev->'lineage'->old_id IS DISTINCT FROM mapping OR component->'slices'->old_id IS DISTINCT FROM line||jsonb_build_object('calculation_id',calc.id,'calculation_line_id',new_line.id) THEN PERFORM erp_pspr_fail('Prior actual earning source remapping mismatch');END IF;
  END LOOP;
  expected:=jsonb_build_object('source_key',source_key,'allocation',allocation);
  IF p->'previous_allocations'->idx IS DISTINCT FROM expected THEN PERFORM erp_pspr_fail('Prior paid allocation differs from native record');END IF;
  pg:=pg+(allocation->>'gross')::numeric;pp:=pp+(allocation->>'pit')::numeric;pl:=pl+(allocation->>'levy')::numeric;idx:=idx+1;
 END LOOP;
 FOR row IN SELECT value FROM jsonb_array_elements(s->'recovery_events') ev WHERE value->>'kind'='withholding' AND value->>'disbursement_id' IS NULL
 AND NOT EXISTS(SELECT 1 FROM jsonb_array_elements(s->'recovery_events') rev WHERE rev.value->>'reverses_id'=ev.value->>'id') LOOP
  SELECT * INTO old_event FROM payroll_psp_recovery_events WHERE company_id=e.company_id AND id=(row->>'id')::integer;
  -- Any zero-cash residual consumes the complete earning pool. Further source
  -- recovery requires a genuine new earning, never recycling this old gross.
  PERFORM erp_pspr_fail('A zero-cash final earning settlement cannot be reused as available gross');
 END LOOP;
 IF jsonb_array_length(p->'previous_sources')<>idx OR jsonb_array_length(p->'previous_allocations')<>idx OR jsonb_array_length(p#>'{component_evidence,body,previous}')<>idx THEN PERFORM erp_pspr_fail('Extra, duplicate or omitted paid-income source');END IF;
 remaining_gross:=gross-pg;remaining_pit:=pit-restored-pp;remaining_levy:=levy-pl;cash:=(e.source_snapshot#>>'{plan,cash_after}')::numeric;
 own:=CASE WHEN same_income THEN e.principal_amount ELSE 0 END;foreign_principal:=e.principal_amount-own;
 net:=cash+e.penalty_amount+foreign_principal;
 IF least(remaining_gross,remaining_pit,remaining_levy,cash)<0 OR (same_income AND own>restored)
 OR remaining_gross<>remaining_pit+own+remaining_levy+net THEN PERFORM erp_pspr_fail('Residual gross, actual tax and cash/noncash settlement do not reconcile');END IF;
 expected:=jsonb_build_object('allocation',jsonb_build_object('gross',erp_pspr_money(remaining_gross),'pit',erp_pspr_money(remaining_pit+own),'levy',erp_pspr_money(remaining_levy),'net',erp_pspr_money(net)),
 'baseline_pit_attribution',erp_pspr_money(remaining_pit),'settlement',jsonb_build_object('cash',erp_pspr_money(cash),'ordinary_withheld','0.00','recovery_same_income_principal',erp_pspr_money(own),
 'recovery_other_income_principal',erp_pspr_money(foreign_principal),'recovery_penalty',erp_pspr_money(e.penalty_amount)),'tax_remittance_inferred',false);
 IF p->'result' IS DISTINCT FROM expected OR p->'component_evidence' IS DISTINCT FROM erp_pspr_salary_components(e.company_id,calc.id,p#>'{component_evidence,body,previous}',remaining_gross)
 OR (SELECT count(*) FROM jsonb_object_keys(p))<>13 THEN PERFORM erp_pspr_fail('Recovery paid gross/tax proof differs from actual earning and debt sources');END IF;
END$$;"""


def upgrade():
    op.execute(_AFTER)


def downgrade():
    op.execute("LOCK TABLE payroll_psp_recovery_events IN ACCESS EXCLUSIVE MODE")
    op.execute("""DO $$ BEGIN
      IF EXISTS (SELECT 1 FROM payroll_psp_recovery_events
                 WHERE source_snapshot#>>'{paid_income,debt_target,scope}'='other_earnings_batch_v1') THEN
        RAISE EXCEPTION 'Cannot remove reviewed multi-period collection history' USING ERRCODE='23514';
      END IF;
    END $$""")
    op.execute(_BEFORE)

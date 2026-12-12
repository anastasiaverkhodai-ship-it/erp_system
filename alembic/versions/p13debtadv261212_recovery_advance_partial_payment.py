"""Verify the V1 partial payment following a genuine advance before debt collection."""
from alembic import op

revision = 'p13debtadv261212'
down_revision = 'p13xmlmeta261212'
branch_labels = None
depends_on = None

_BEFORE = r"""CREATE OR REPLACE FUNCTION erp_pspr_paid_source_check(e payroll_psp_recovery_events) RETURNS void LANGUAGE plpgsql AS $$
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
  IF row->>'kind'='advance' THEN
   DECLARE
    adv payroll_advances%ROWTYPE; rate_row payroll_statutory_rates%ROWTYPE;
    snap jsonb; tax jsonb; components text[]:='{}'; name text; expected_request jsonb;
    employee_pit numeric; employee_levy numeric; subtotal numeric;
   BEGIN
    -- Serialize native evidence and posting changes with collection.
    PERFORM pg_advisory_xact_lock(13261212,(row#>>'{row,id}')::integer);
    PERFORM erp_pspr_snapshot('payroll_advances',e.company_id,row->'row');
    PERFORM erp_pspr_snapshot('journal_entries',e.company_id,row->'journal');
    IF EXISTS (SELECT 1 FROM journal_entries WHERE company_id=e.company_id
                AND reversal_of_id=(row#>>'{journal,id}')::integer AND status='posted') THEN
      PERFORM erp_pspr_fail('A reversed advance cannot finance a recovery');
    END IF;
    SELECT * INTO adv FROM payroll_advances
      WHERE company_id=e.company_id AND id=(row#>>'{row,id}')::integer;
    IF adv.id IS NULL OR adv.employment_contract_id<>calc.employment_contract_id
        OR adv.payroll_period_id<>calc.payroll_period_id OR adv.withheld_amount<>0
        OR adv.currency_code<>'UAH' OR adv.calculation_snapshot_json IS NULL
        OR row#>>'{journal,status}' IS DISTINCT FROM 'posted'
        OR (row#>>'{journal,entry_date}')::date IS DISTINCT FROM adv.payment_date
        OR (row#>>'{journal,payroll_advance_id}')::integer IS DISTINCT FROM adv.id THEN
      PERFORM erp_pspr_fail('Posted automatic advance for this earning required');
    END IF;
    snap:=adv.calculation_snapshot_json::jsonb;
    expected_request:=jsonb_build_object('company_id',e.company_id,'employment_contract_id',adv.employment_contract_id,
       'payroll_period_id',adv.payroll_period_id,'bank_account_id',adv.bank_account_id,
       'advance_percentage',adv.advance_percentage::numeric(10,4)::text,'payment_date',adv.payment_date);
    IF snap->'version' IS DISTINCT FROM '1'::jsonb
       OR snap->'employee_id' IS DISTINCT FROM to_jsonb(e.employee_id)
       OR snap->'request' IS DISTINCT FROM expected_request
       OR snap->'social_benefit_applied' IS DISTINCT FROM 'false'::jsonb
       OR (snap->>'gross_amount')::numeric IS DISTINCT FROM adv.calculated_amount
       OR (snap->>'net_amount')::numeric IS DISTINCT FROM adv.paid_amount
       OR (snap->>'minimum_net_amount')::numeric IS DISTINCT FROM adv.minimum_due_amount
       OR adv.minimum_due_amount<0 OR adv.minimum_due_amount>adv.paid_amount
       OR adv.calculated_amount<=0 OR adv.paid_amount<=0
       OR jsonb_typeof(snap->'tax_lines') IS DISTINCT FROM 'array'
       OR jsonb_array_length(snap->'tax_lines') IS DISTINCT FROM 3 THEN
      PERFORM erp_pspr_fail('Automatic advance source is inconsistent');
    END IF;
    FOR tax IN SELECT value FROM jsonb_array_elements(snap->'tax_lines') LOOP
      name:=tax->>'component';
      SELECT * INTO rate_row FROM payroll_statutory_rates
        WHERE id=(tax->>'source_rate_id')::integer AND company_id=e.company_id;
      IF name IS NULL OR name=ANY(components)
         OR name NOT IN ('personal_income_tax','military_levy','unified_social_contribution')
         OR rate_row.id IS NULL OR rate_row.component IS DISTINCT FROM name
         OR tax->'source_rate_id' IS DISTINCT FROM to_jsonb(rate_row.id)
         OR rate_row.employee_id IS NOT NULL AND (rate_row.employee_id<>e.employee_id OR nullif(btrim(rate_row.source_reference),'') IS NULL)
         OR rate_row.effective_from>adv.payment_date OR rate_row.effective_to<adv.payment_date
         OR tax->>'rate_effective_from' IS DISTINCT FROM rate_row.effective_from::text
         OR tax->>'rate_effective_to' IS DISTINCT FROM rate_row.effective_to::text
         OR tax->'source_tax_evidence_id' IS DISTINCT FROM coalesce(to_jsonb(rate_row.tax_evidence_id),'null'::jsonb)
         OR nullif(btrim(tax->>'source_reference'),'') IS DISTINCT FROM btrim(rate_row.source_reference)
         OR (tax->>'rate')::numeric IS DISTINCT FROM rate_row.rate OR rate_row.rate<0
         OR (tax->>'base_amount') IS NULL OR (tax->>'base_amount')::numeric<0
         OR (tax->>'amount')::numeric IS DISTINCT FROM round((tax->>'base_amount')::numeric*rate_row.rate,2) THEN
        PERFORM erp_pspr_fail('Automatic advance historical rate or component differs');
      END IF;
      components:=array_append(components,name);
      IF name='personal_income_tax' THEN employee_pit:=(tax->>'amount')::numeric;
      ELSIF name='military_levy' THEN employee_levy:=(tax->>'amount')::numeric; END IF;
    END LOOP;
    subtotal:=employee_pit+employee_levy;
    IF (snap->>'withholding_amount')::numeric IS DISTINCT FROM subtotal
       OR adv.calculated_amount-adv.paid_amount IS DISTINCT FROM subtotal THEN
      PERFORM erp_pspr_fail('Advance withholding does not reconcile');
    END IF;
    source_key:='advance:'||adv.id;
    allocation:=jsonb_build_object('gross',erp_pspr_money(adv.calculated_amount),'net',erp_pspr_money(adv.paid_amount),
      'pit',erp_pspr_money(employee_pit),'levy',erp_pspr_money(employee_levy));
    component:=p#>ARRAY['component_evidence','body','previous',idx::text];
    IF p->'previous_sources'->idx IS DISTINCT FROM jsonb_build_object('kind','advance','advance_id',adv.id,
         'journal_id',(row#>>'{journal,id}')::integer,'source_key',source_key)
       OR p->'previous_allocations'->idx IS DISTINCT FROM jsonb_build_object('source_key',source_key,'allocation',allocation)
       OR component->>'settlement_id' IS DISTINCT FROM source_key
       OR (SELECT sum((value->>'gross')::numeric) FROM jsonb_array_elements(component->'slices')) IS DISTINCT FROM adv.calculated_amount THEN
      PERFORM erp_pspr_fail('Prior advance allocation differs from verified source');
    END IF;
    pg:=pg+adv.calculated_amount;pp:=pp+employee_pit;pl:=pl+employee_levy;idx:=idx+1;
    CONTINUE;
   END;
  END IF;
  IF row->>'kind'<>'payment' THEN PERFORM erp_pspr_fail('Unknown prior settlement');END IF;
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

_PARTIAL = r"""CREATE FUNCTION erp_pspr_advance_payment(rec payroll_paid_income, aid integer, ajid integer,
  checked_amounts jsonb, checked_slice jsonb, debt_id integer, cid integer) RETURNS jsonb LANGUAGE plpgsql AS $$
DECLARE env jsonb; b jsonb; p payroll_disbursements%ROWTYPE; j journal_entries%ROWTYPE; c payroll_calculations%ROWTYPE;
 stat payroll_statutory_results%ROWTYPE; advance payroll_advances%ROWTYPE; debt payroll_psp_recovery_cases%ROWTYPE;
 part jsonb; expected jsonb; g numeric; pit numeric; levy numeric; net numeric; left_net numeric; idx integer:=0;
BEGIN
 env:=rec.snapshot_json::jsonb;b:=env->'body';
 SELECT * INTO p FROM payroll_disbursements WHERE company_id=rec.company_id AND id=rec.payroll_disbursement_id;
 SELECT * INTO j FROM journal_entries WHERE company_id=rec.company_id AND id=rec.journal_entry_id;
 SELECT * INTO c FROM payroll_calculations WHERE company_id=rec.company_id AND id=p.payroll_calculation_id;
 SELECT * INTO stat FROM payroll_statutory_results WHERE company_id=rec.company_id AND payroll_calculation_id=c.id;
 IF p.id IS NULL OR j.id IS NULL OR stat.id IS NULL OR j.payroll_disbursement_id<>p.id OR j.status<>'posted' OR p.cancelled_at IS NOT NULL OR p.reversed_on IS NOT NULL
 OR b->>'schema' IS DISTINCT FROM 'PAYROLL_PAID_INCOME_V1' OR b->>'policy' IS DISTINCT FROM 'PROSPECTIVE_REMAINING_NET_SHARE_V1' OR b->>'tax_remittance_inferred' IS DISTINCT FROM 'false'
 OR env->>'sha256' IS DISTINCT FROM erp_psp_digest(b) OR (b->>'company_id')::integer IS DISTINCT FROM rec.company_id
 OR (b->>'payment_id')::integer IS DISTINCT FROM p.id OR (b->>'journal_id')::integer IS DISTINCT FROM j.id
 OR (b->>'calculation_id')::integer IS DISTINCT FROM c.id OR (b->>'statutory_result_id')::integer IS DISTINCT FROM stat.id
 OR (b->>'cash')::numeric IS DISTINCT FROM p.amount OR (b->>'non_tax_withheld')::numeric IS DISTINCT FROM p.withheld_amount
 OR (b->>'payment_date')::date IS DISTINCT FROM p.payment_date THEN PERFORM erp_pspr_fail('Actual immutable prior paid-income source required');END IF;
 SELECT coalesce(sum(amount) FILTER(WHERE component='personal_income_tax'),0),coalesce(sum(amount) FILTER(WHERE component='military_levy'),0)
 INTO pit,levy FROM payroll_statutory_result_lines WHERE company_id=rec.company_id AND payroll_statutory_result_id=stat.id;
 g:=stat.gross_amount;
 IF (b#>>'{monthly_source,gross}')::numeric IS DISTINCT FROM g OR (b#>>'{monthly_source,pit}')::numeric IS DISTINCT FROM pit OR (b#>>'{monthly_source,levy}')::numeric IS DISTINCT FROM levy
 OR b->'statutory_line_ids' IS DISTINCT FROM (SELECT jsonb_agg(id ORDER BY id) FROM payroll_statutory_result_lines WHERE company_id=rec.company_id AND payroll_statutory_result_id=stat.id)
 OR (SELECT to_char(start_date,'YYYY-MM') FROM payroll_periods WHERE company_id=rec.company_id AND id=c.payroll_period_id) IS DISTINCT FROM b->>'accrual_month' THEN PERFORM erp_pspr_fail('Prior paid-income native statutory amounts mismatch');END IF;
 -- The caller has already checked this exact automatic advance, its tax
 -- components, rates and journal against the complete settlement inventory.
 SELECT a.* INTO advance FROM payroll_advances a
   WHERE a.company_id=rec.company_id AND a.id=aid AND a.payroll_period_id=c.payroll_period_id
     AND a.employment_contract_id=c.employment_contract_id;
 SELECT rc.* INTO debt FROM payroll_psp_recovery_cases rc WHERE rc.company_id=rec.company_id AND rc.id=debt_id;
 IF advance.id IS NULL OR debt.id IS NULL OR p.employee_id IS DISTINCT FROM debt.employee_id
   OR p.payroll_calculation_id IS DISTINCT FROM cid OR p.withheld_amount<>0 OR p.confirmed_at IS NULL
   OR j.entry_date IS DISTINCT FROM p.payment_date OR j.reversal_of_id IS NOT NULL
   OR p.payment_date<advance.payment_date OR p.payment_date>debt.assessed_on
   OR rec.created_at>=debt.created_at OR b->'component_issue' IS DISTINCT FROM 'null'::jsonb
   OR NOT EXISTS (SELECT 1 FROM journal_entries ja WHERE ja.company_id=rec.company_id AND ja.id=ajid
     AND ja.payroll_advance_id=aid AND ja.status='posted' AND ja.reversal_of_id IS NULL)
   OR EXISTS (SELECT 1 FROM journal_entries reversed_journal WHERE reversed_journal.company_id=rec.company_id
      AND reversed_journal.reversal_of_id=j.id AND reversed_journal.status='posted') THEN
   PERFORM erp_pspr_fail('Prior partial payment must follow its advance and predate debt registration');
 END IF;
 IF b->'previous_sources' IS DISTINCT FROM jsonb_build_array(jsonb_build_object('advance_id',aid,'journal_id',ajid))
   OR b#>'{component_evidence,body,previous}' IS DISTINCT FROM jsonb_build_array(checked_slice)
   OR jsonb_typeof(b->'previous_allocations') IS DISTINCT FROM 'array'
   OR jsonb_array_length(b->'previous_allocations') IS DISTINCT FROM 1 THEN
   PERFORM erp_pspr_fail('Prior payment must prove exactly this advance and component allocation');
 END IF;
 part:=b#>'{previous_allocations,0}';
 IF NOT erp_psp_keys(part,ARRAY['gross','pit','levy','net'])
   OR (part->>'gross')::numeric IS DISTINCT FROM advance.calculated_amount
   OR (part->>'net')::numeric IS DISTINCT FROM advance.paid_amount
   OR (part->>'gross')::numeric IS DISTINCT FROM (checked_amounts->>'gross')::numeric
   OR (part->>'net')::numeric IS DISTINCT FROM (checked_amounts->>'net')::numeric
   OR (part->>'pit')::numeric IS DISTINCT FROM (checked_amounts->>'pit')::numeric
   OR (part->>'levy')::numeric IS DISTINCT FROM (checked_amounts->>'levy')::numeric THEN
   PERFORM erp_pspr_fail('Prior payment differs from native advance gross and taxes');
 END IF;
 g:=g-(part->>'gross')::numeric;
 pit:=pit-(part->>'pit')::numeric;
 levy:=levy-(part->>'levy')::numeric;
 idx:=1;
 IF least(g,pit,levy)<0 THEN PERFORM erp_pspr_fail('Prior advance exceeds the actual monthly sources'); END IF;

 net:=p.amount+p.withheld_amount;left_net:=g-pit-levy;
 IF p.amount<=0 OR p.withheld_amount<0 OR net>left_net OR g<0 THEN PERFORM erp_pspr_fail('Prior payment exceeds actual earning pool');END IF;
 IF net<>left_net THEN pit:=round(pit*net/left_net,2);levy:=round(levy*net/left_net,2);END IF;
 expected:=jsonb_build_object('gross',erp_pspr_money(net+pit+levy),'pit',erp_pspr_money(pit),'levy',erp_pspr_money(levy),'net',erp_pspr_money(net));
 IF b->'allocation' IS DISTINCT FROM expected OR jsonb_array_length(b#>'{component_evidence,body,previous}')<>idx
 OR b->'component_evidence' IS DISTINCT FROM erp_pspr_salary_components(rec.company_id,c.id,b#>'{component_evidence,body,previous}',net+pit+levy) THEN PERFORM erp_pspr_fail('Prior paid-income arithmetic or native component proof invalid');END IF;
 RETURN b;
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
  IF row->>'kind'='advance' THEN
   DECLARE
    adv payroll_advances%ROWTYPE; rate_row payroll_statutory_rates%ROWTYPE;
    snap jsonb; tax jsonb; components text[]:='{}'; name text; expected_request jsonb;
    employee_pit numeric; employee_levy numeric; subtotal numeric;
   BEGIN
    -- Serialize native evidence and posting changes with collection.
    PERFORM pg_advisory_xact_lock(13261212,(row#>>'{row,id}')::integer);
    PERFORM erp_pspr_snapshot('payroll_advances',e.company_id,row->'row');
    PERFORM erp_pspr_snapshot('journal_entries',e.company_id,row->'journal');
    IF EXISTS (SELECT 1 FROM journal_entries WHERE company_id=e.company_id
                AND reversal_of_id=(row#>>'{journal,id}')::integer AND status='posted') THEN
      PERFORM erp_pspr_fail('A reversed advance cannot finance a recovery');
    END IF;
    SELECT * INTO adv FROM payroll_advances
      WHERE company_id=e.company_id AND id=(row#>>'{row,id}')::integer;
    IF adv.id IS NULL OR adv.employment_contract_id<>calc.employment_contract_id
        OR adv.payroll_period_id<>calc.payroll_period_id OR adv.withheld_amount<>0
        OR adv.currency_code<>'UAH' OR adv.calculation_snapshot_json IS NULL
        OR row#>>'{journal,status}' IS DISTINCT FROM 'posted'
        OR (row#>>'{journal,entry_date}')::date IS DISTINCT FROM adv.payment_date
        OR (row#>>'{journal,payroll_advance_id}')::integer IS DISTINCT FROM adv.id THEN
      PERFORM erp_pspr_fail('Posted automatic advance for this earning required');
    END IF;
    snap:=adv.calculation_snapshot_json::jsonb;
    expected_request:=jsonb_build_object('company_id',e.company_id,'employment_contract_id',adv.employment_contract_id,
       'payroll_period_id',adv.payroll_period_id,'bank_account_id',adv.bank_account_id,
       'advance_percentage',adv.advance_percentage::numeric(10,4)::text,'payment_date',adv.payment_date);
    IF snap->'version' IS DISTINCT FROM '1'::jsonb
       OR snap->'employee_id' IS DISTINCT FROM to_jsonb(e.employee_id)
       OR snap->'request' IS DISTINCT FROM expected_request
       OR snap->'social_benefit_applied' IS DISTINCT FROM 'false'::jsonb
       OR (snap->>'gross_amount')::numeric IS DISTINCT FROM adv.calculated_amount
       OR (snap->>'net_amount')::numeric IS DISTINCT FROM adv.paid_amount
       OR (snap->>'minimum_net_amount')::numeric IS DISTINCT FROM adv.minimum_due_amount
       OR adv.minimum_due_amount<0 OR adv.minimum_due_amount>adv.paid_amount
       OR adv.calculated_amount<=0 OR adv.paid_amount<=0
       OR jsonb_typeof(snap->'tax_lines') IS DISTINCT FROM 'array'
       OR jsonb_array_length(snap->'tax_lines') IS DISTINCT FROM 3 THEN
      PERFORM erp_pspr_fail('Automatic advance source is inconsistent');
    END IF;
    FOR tax IN SELECT value FROM jsonb_array_elements(snap->'tax_lines') LOOP
      name:=tax->>'component';
      SELECT * INTO rate_row FROM payroll_statutory_rates
        WHERE id=(tax->>'source_rate_id')::integer AND company_id=e.company_id;
      IF name IS NULL OR name=ANY(components)
         OR name NOT IN ('personal_income_tax','military_levy','unified_social_contribution')
         OR rate_row.id IS NULL OR rate_row.component IS DISTINCT FROM name
         OR tax->'source_rate_id' IS DISTINCT FROM to_jsonb(rate_row.id)
         OR rate_row.employee_id IS NOT NULL AND (rate_row.employee_id<>e.employee_id OR nullif(btrim(rate_row.source_reference),'') IS NULL)
         OR rate_row.effective_from>adv.payment_date OR rate_row.effective_to<adv.payment_date
         OR tax->>'rate_effective_from' IS DISTINCT FROM rate_row.effective_from::text
         OR tax->>'rate_effective_to' IS DISTINCT FROM rate_row.effective_to::text
         OR tax->'source_tax_evidence_id' IS DISTINCT FROM coalesce(to_jsonb(rate_row.tax_evidence_id),'null'::jsonb)
         OR nullif(btrim(tax->>'source_reference'),'') IS DISTINCT FROM btrim(rate_row.source_reference)
         OR (tax->>'rate')::numeric IS DISTINCT FROM rate_row.rate OR rate_row.rate<0
         OR (tax->>'base_amount') IS NULL OR (tax->>'base_amount')::numeric<0
         OR (tax->>'amount')::numeric IS DISTINCT FROM round((tax->>'base_amount')::numeric*rate_row.rate,2) THEN
        PERFORM erp_pspr_fail('Automatic advance historical rate or component differs');
      END IF;
      components:=array_append(components,name);
      IF name='personal_income_tax' THEN employee_pit:=(tax->>'amount')::numeric;
      ELSIF name='military_levy' THEN employee_levy:=(tax->>'amount')::numeric; END IF;
    END LOOP;
    subtotal:=employee_pit+employee_levy;
    IF (snap->>'withholding_amount')::numeric IS DISTINCT FROM subtotal
       OR adv.calculated_amount-adv.paid_amount IS DISTINCT FROM subtotal THEN
      PERFORM erp_pspr_fail('Advance withholding does not reconcile');
    END IF;
    source_key:='advance:'||adv.id;
    allocation:=jsonb_build_object('gross',erp_pspr_money(adv.calculated_amount),'net',erp_pspr_money(adv.paid_amount),
      'pit',erp_pspr_money(employee_pit),'levy',erp_pspr_money(employee_levy));
    component:=p#>ARRAY['component_evidence','body','previous',idx::text];
    IF p->'previous_sources'->idx IS DISTINCT FROM jsonb_build_object('kind','advance','advance_id',adv.id,
         'journal_id',(row#>>'{journal,id}')::integer,'source_key',source_key)
       OR p->'previous_allocations'->idx IS DISTINCT FROM jsonb_build_object('source_key',source_key,'allocation',allocation)
       OR component->>'settlement_id' IS DISTINCT FROM source_key
       OR (SELECT sum((value->>'gross')::numeric) FROM jsonb_array_elements(component->'slices')) IS DISTINCT FROM adv.calculated_amount THEN
      PERFORM erp_pspr_fail('Prior advance allocation differs from verified source');
    END IF;
    pg:=pg+adv.calculated_amount;pp:=pp+employee_pit;pl:=pl+employee_levy;idx:=idx+1;
    CONTINUE;
   END;
  END IF;
  IF row->>'kind'<>'payment' THEN PERFORM erp_pspr_fail('Unknown prior settlement');END IF;
  IF row#>>'{journal,status}' IS DISTINCT FROM 'posted' THEN PERFORM erp_pspr_fail('Unposted reservation has no actual paid gross/tax allocation');END IF;
  prev:=p->'previous_sources'->idx;source_key:='payment:'||(row#>>'{row,id}');
  PERFORM pg_advisory_xact_lock(13261213,(row#>>'{row,id}')::integer);
  SELECT * INTO rec FROM payroll_paid_income WHERE company_id=e.company_id AND payroll_disbursement_id=(row#>>'{row,id}')::integer;
  IF rec.id IS NULL OR prev->>'kind' IS DISTINCT FROM 'payment' OR prev->>'source_key' IS DISTINCT FROM source_key
   OR (prev->>'payment_id')::integer IS DISTINCT FROM rec.payroll_disbursement_id
   OR to_jsonb(rec) IS DISTINCT FROM to_jsonb(jsonb_populate_record(NULL::payroll_paid_income,prev->'paid_income_record'))
   OR (SELECT count(*) FROM jsonb_object_keys(prev->'paid_income_record'))<>(SELECT count(*) FROM jsonb_object_keys(to_jsonb(rec)))
   THEN PERFORM erp_pspr_fail('Actual prior paid-income source cannot be omitted or substituted');END IF;
  IF idx=1 AND p#>>'{previous_sources,0,kind}'='advance' THEN
    IF same_income OR cardinality(ids)<>1 OR s->'recognition' IS DISTINCT FROM '[]'::jsonb
       OR jsonb_array_length(p->'previous_sources')<>2 THEN
      PERFORM erp_pspr_fail('Mixed settlement requires one prior advance and one partial payment on uncorrected income');
    END IF;
    old_body:=erp_pspr_advance_payment(rec,(p#>>'{previous_sources,0,advance_id}')::integer,
      (p#>>'{previous_sources,0,journal_id}')::integer,p#>'{previous_allocations,0,allocation}',
      p#>'{component_evidence,body,previous,0}',c.id,calc.id);
  ELSE
    old_body:=erp_pspr_old_paid_record(rec);
  END IF;
  allocation:=old_body->'allocation';original_id:=(old_body->>'calculation_id')::integer;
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

_RETAIN = r"""CREATE FUNCTION erp_pspr_retain_prior_payment() RETURNS trigger LANGUAGE plpgsql AS $$
DECLARE payment_id integer; company integer; journal integer;
BEGIN
  IF TG_TABLE_NAME='payroll_disbursements' THEN
    IF TG_OP='UPDATE' AND NEW IS NOT DISTINCT FROM OLD THEN RETURN NEW; END IF;
    company:=OLD.company_id;
    payment_id:=OLD.id;
  ELSIF TG_OP='INSERT' THEN
    IF NEW.reversal_of_id IS NULL THEN RETURN NEW; END IF;
    company:=NEW.company_id;
    journal:=NEW.reversal_of_id;
  ELSE
    IF TG_OP='UPDATE' AND NEW IS NOT DISTINCT FROM OLD THEN RETURN NEW; END IF;
    company:=OLD.company_id;
    payment_id:=OLD.payroll_disbursement_id;
    journal:=OLD.reversal_of_id;
  END IF;
  IF journal IS NOT NULL THEN
    SELECT j.payroll_disbursement_id INTO payment_id
    FROM journal_entries j WHERE j.company_id=company AND j.id=journal;
  END IF;
  IF payment_id IS NOT NULL THEN
    PERFORM pg_advisory_xact_lock(13261213,payment_id);
    IF EXISTS (
      SELECT 1 FROM payroll_psp_recovery_events e
      WHERE e.company_id=company AND e.kind='withholding'
        AND e.source_snapshot#>'{paid_income,previous_sources}' @>
          jsonb_build_array(jsonb_build_object('kind','payment','payment_id',payment_id))
        AND NOT EXISTS (SELECT 1 FROM payroll_psp_recovery_events rev
          WHERE rev.company_id=e.company_id AND rev.kind='reversal' AND rev.reverses_id=e.id)
    ) THEN
      PERFORM erp_pspr_fail('Prior payroll payment is bound to an active recovery');
    END IF;
  END IF;
  IF TG_OP='DELETE' THEN RETURN OLD; END IF;
  RETURN NEW;
END $$;"""

def upgrade():
    op.execute(_PARTIAL)
    op.execute(_AFTER)
    op.execute(_RETAIN)
    op.execute("""CREATE TRIGGER pspr_retain_prior_payment BEFORE UPDATE OR DELETE ON payroll_disbursements
                  FOR EACH ROW EXECUTE FUNCTION erp_pspr_retain_prior_payment()""")
    op.execute("""CREATE TRIGGER pspr_retain_prior_payment_journal BEFORE INSERT OR UPDATE OR DELETE ON journal_entries
                  FOR EACH ROW EXECUTE FUNCTION erp_pspr_retain_prior_payment()""")


def downgrade():
    op.execute('LOCK TABLE payroll_psp_recovery_events IN ACCESS EXCLUSIVE MODE')
    op.execute("""DO $$ BEGIN
      IF EXISTS(SELECT 1 FROM payroll_psp_recovery_events e
        WHERE e.source_snapshot#>'{paid_income,previous_sources}' @> '[{"kind":"advance"},{"kind":"payment"}]'::jsonb)
      THEN RAISE EXCEPTION 'Cannot remove retained mixed recovery settlement history' USING ERRCODE='23514';
      END IF;
    END $$;""")
    op.execute("DROP TRIGGER pspr_retain_prior_payment_journal ON journal_entries")
    op.execute("DROP TRIGGER pspr_retain_prior_payment ON payroll_disbursements")
    op.execute("DROP FUNCTION erp_pspr_retain_prior_payment()")
    op.execute(_BEFORE)
    op.execute("DROP FUNCTION erp_pspr_advance_payment(payroll_paid_income,integer,integer,jsonb,jsonb,integer,integer)")

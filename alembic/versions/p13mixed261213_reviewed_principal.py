"""Bind explicit per-revision principal amounts to independently reviewed authority.

The pre-upgrade definitions are frozen here for a deterministic rollback.
All single-income and other-income validations are retained.
"""
from alembic import op

revision = "p13mixed261213"
down_revision = "p13xmlsrc261212"
branch_labels = None
depends_on = None

_EVIDENCE = r"""CREATE OR REPLACE FUNCTION erp_pspr_evidence_check(e payroll_psp_recovery_evidence) RETURNS void LANGUAGE plpgsql AS $$
DECLARE d payroll_psp_documents%ROWTYPE; body jsonb; expected_kind text; f jsonb; item jsonb; numeric_value numeric;
BEGIN
 SELECT * INTO d FROM payroll_psp_documents WHERE company_id=e.company_id AND employee_id=e.employee_id AND id=e.document_id;
 expected_kind:=CASE e.kind WHEN 'actual_withholding' THEN 'psp_actual_withholding' WHEN 'collection_authority' THEN 'psp_collection_authority'
 WHEN 'employer_coverage' THEN 'psp_employer_coverage' WHEN 'employer_repayment' THEN 'psp_employer_repayment' WHEN 'personal_repayment' THEN 'psp_personal_repayment'
 WHEN 'annual_declaration' THEN 'psp_annual_declaration' WHEN 'event_reversal' THEN 'psp_recovery_reversal' END;
 IF d.id IS NULL OR d.subject_key<>'employee' OR d.document_kind IS DISTINCT FROM expected_kind OR d.created_by=e.verified_by THEN PERFORM erp_pspr_fail('Recovery needs actual independently verified taxpayer document'); END IF;
 PERFORM erp_psp_document_check(d);
 body:=jsonb_build_object('id',d.id,'fingerprint',d.fingerprint,'body',erp_psp_document_body(d)); f:=e.facts;
 IF e.source_snapshot IS DISTINCT FROM body OR e.source_sha256 IS DISTINCT FROM erp_psp_digest(body) OR f->>'kind' IS DISTINCT FROM e.kind
 OR e.fingerprint IS DISTINCT FROM erp_psp_digest(jsonb_build_object('document_id',e.document_id,'facts',f,'verification_reference',e.verification_reference,'request_key',e.request_key))
 THEN PERFORM erp_pspr_fail('Recovery evidence exact content fingerprint mismatch'); END IF;
 IF EXISTS(SELECT 1 FROM jsonb_each(f) x WHERE x.value='null'::jsonb AND x.key NOT IN ('applicable_to','penalty_liability_account_id','fully_repaid_on','termination_contract_id')) THEN PERFORM erp_pspr_fail('Required documentary fact cannot be null'); END IF;
 IF e.kind='collection_authority' THEN
  IF NOT erp_psp_keys(f,ARRAY['kind','applicable_from','applicable_to','legal_basis_reference','maximum_percentage','aggregate_includes_other_deductions','taxable_post_tax_income_only','employee_receivable_account_id','penalty_liability_account_id','accounting_basis_reference','collection_base_mode'])
  OR (f->>'maximum_percentage')::numeric NOT BETWEEN 0.0001 AND 100 OR f->'aggregate_includes_other_deductions' IS DISTINCT FROM 'true'::jsonb OR f->'taxable_post_tax_income_only' IS DISTINCT FROM 'true'::jsonb
  OR f->>'collection_base_mode'<>'remaining_taxable_post_tax_income' OR length(trim(f->>'legal_basis_reference'))<10 OR length(trim(f->>'accounting_basis_reference'))<10
  OR (f->>'employee_receivable_account_id')::integer<=0 OR (f->>'applicable_from')::date IS NULL OR (f->>'applicable_to')::date<(f->>'applicable_from')::date THEN PERFORM erp_pspr_fail('Actual applicable collection and accounting authority required'); END IF;
 ELSIF e.kind='actual_withholding' THEN
  IF NOT erp_psp_keys(f,ARRAY['kind','payroll_period_id','original_calculation_ids','actual_pit_withheld','withholding_date','issuer_employer_key','source_transaction_references'])
  OR (f->>'payroll_period_id')::integer<=0 OR jsonb_array_length(f->'original_calculation_ids')<1 OR jsonb_array_length(f->'source_transaction_references')<1
  OR (f->>'withholding_date')::date>d.issued_on OR f->>'issuer_employer_key' !~ '^UA:[0-9]{8}([0-9]{2})?$' THEN PERFORM erp_pspr_fail('Actual original withholding document facts incomplete'); END IF;
 ELSIF e.kind='employer_coverage' THEN
  IF NOT erp_psp_keys(f,ARRAY['kind','violation_ids','violation_month','all_employer_keys','all_employers_declared_by_taxpayer','withdrawal_document_ids'])
  OR f->'all_employers_declared_by_taxpayer' IS DISTINCT FROM 'true'::jsonb OR jsonb_array_length(f->'violation_ids')<1 OR jsonb_array_length(f->'all_employer_keys')<1
  OR extract(day from (f->>'violation_month')::date)<>1 OR d.valid_from IS DISTINCT FROM (f->>'violation_month')::date
  OR (SELECT count(DISTINCT value) FROM jsonb_array_elements_text(f->'all_employer_keys'))<>jsonb_array_length(f->'all_employer_keys')
  OR (SELECT jsonb_agg(k ORDER BY k) FROM jsonb_object_keys(f->'withdrawal_document_ids') k) IS DISTINCT FROM (SELECT jsonb_agg(v ORDER BY v) FROM jsonb_array_elements_text(f->'all_employer_keys') v)
  THEN PERFORM erp_pspr_fail('Complete actual employer and withdrawal membership required'); END IF;
 ELSIF e.kind='employer_repayment' THEN
  IF NOT erp_psp_keys(f,ARRAY['kind','employer_key','employee_identity_reference','violation_ids','assessed_principal','assessed_penalty','repaid_principal','repaid_penalty','fully_repaid_on','withdrawal_received_on','source_operation_references'])
  OR (f->>'assessed_principal')::numeric<>(f->>'assessed_penalty')::numeric OR (f->>'repaid_principal')::numeric>(f->>'assessed_principal')::numeric OR (f->>'repaid_penalty')::numeric>(f->>'assessed_penalty')::numeric
  OR jsonb_array_length(f->'source_operation_references')<1 OR length(trim(f->>'employee_identity_reference'))<1 OR f->>'employer_key' !~ '^UA:[0-9]{8}([0-9]{2})?$'
  OR ((f->>'fully_repaid_on') IS NOT NULL AND ((f->>'fully_repaid_on')::date NOT BETWEEN (f->>'withdrawal_received_on')::date AND d.issued_on
    OR (f->>'repaid_principal')::numeric<>(f->>'assessed_principal')::numeric OR (f->>'repaid_penalty')::numeric<>(f->>'assessed_penalty')::numeric)) THEN PERFORM erp_pspr_fail('Employer full repayment statement is incomplete or inconsistent'); END IF;
 ELSIF e.kind='personal_repayment' THEN
  IF NOT erp_psp_keys(f,ARRAY['kind','case_id','principal','penalty','paid_on','accepted_annual_declaration_reference','actual_budget_payment_reference'])
  OR (f->>'paid_on')::date>d.issued_on OR length(trim(f->>'accepted_annual_declaration_reference'))<8 OR length(trim(f->>'actual_budget_payment_reference'))<8 THEN PERFORM erp_pspr_fail('Actual personal budget payment and accepted annual liability required'); END IF;
 ELSIF e.kind='annual_declaration' THEN
  IF NOT erp_psp_keys(f,ARRAY['kind','case_id','tax_year','principal','penalty','declaration_reference','statement_received_on','termination_contract_id'])
  OR (f->>'tax_year')::integer<>2026 OR (f->>'statement_received_on')::date>d.received_on OR length(trim(f->>'declaration_reference'))<8 THEN PERFORM erp_pspr_fail('Actual annual declaration receipt required'); END IF;
 ELSE
  IF NOT erp_psp_keys(f,ARRAY['kind','event_id','reversed_on','original_source_sha256','actual_reversal_reference']) OR (f->>'event_id')::integer<=0 OR (f->>'reversed_on')::date>d.issued_on
  OR f->>'original_source_sha256' !~ '^[0-9a-f]{64}$' OR length(trim(f->>'actual_reversal_reference'))<10 THEN PERFORM erp_pspr_fail('Actual independently documented reversal required'); END IF;
 END IF;
 FOR item IN SELECT jsonb_build_object('key',key,'value',value) FROM jsonb_each(f) WHERE key IN ('actual_pit_withheld','assessed_principal','assessed_penalty','repaid_principal','repaid_penalty','principal','penalty') LOOP
  numeric_value:=(item->>'value')::numeric;
  IF numeric_value IS NULL OR numeric_value<0 OR numeric_value='NaN'::numeric OR numeric_value<>round(numeric_value,2) THEN PERFORM erp_pspr_fail('Documentary amounts must be finite nonnegative cents'); END IF;
 END LOOP;
END$$;"""

_PAID = r"""CREATE OR REPLACE FUNCTION erp_pspr_paid_source_check(e payroll_psp_recovery_events) RETURNS void LANGUAGE plpgsql AS $$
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

_SCOPE = r"""  IF f ? 'allocation' THEN
   IF NOT erp_psp_keys(f->'allocation',ARRAY['case_id','income_calculation_id','collection_date','revisions'])
    OR jsonb_typeof(f#>'{allocation,case_id}') IS DISTINCT FROM 'number'
    OR jsonb_typeof(f#>'{allocation,income_calculation_id}') IS DISTINCT FROM 'number'
    OR jsonb_typeof(f#>'{allocation,revisions}') IS DISTINCT FROM 'array'
    OR jsonb_array_length(f#>'{allocation,revisions}') < 2
    OR (f#>>'{allocation,collection_date}')::date IS NULL
    OR (f#>>'{allocation,collection_date}')::date < greatest(d.received_on,d.valid_from,(f->>'applicable_from')::date)
    OR (f#>>'{allocation,collection_date}')::date > d.valid_to
    OR (f#>>'{allocation,collection_date}')::date > (f->>'applicable_to')::date
    OR NOT EXISTS (SELECT 1 FROM payroll_psp_recovery_cases k
       JOIN payroll_calculations x ON x.company_id=k.company_id
       JOIN employment_contracts h ON h.company_id=k.company_id AND h.id=x.employment_contract_id AND h.employee_id=k.employee_id
       WHERE k.company_id=e.company_id AND k.employee_id=e.employee_id AND k.kind='pcu_169_4_4'
         AND k.id=(f#>>'{allocation,case_id}')::integer AND x.id=(f#>>'{allocation,income_calculation_id}')::integer
         AND k.assessed_on<=(f#>>'{allocation,collection_date}')::date)
    THEN PERFORM erp_pspr_fail('Reviewed allocation must identify an existing employee case, income and date'); END IF;
   FOR item IN SELECT value FROM jsonb_array_elements(f#>'{allocation,revisions}') LOOP
    IF NOT erp_psp_keys(item,ARRAY['revision_id','principal'])
      OR jsonb_typeof(item->'revision_id') IS DISTINCT FROM 'number' OR (item->>'revision_id')::integer<=0
      OR jsonb_typeof(item->'principal') IS DISTINCT FROM 'string'
      OR (item->>'principal') !~ '^[0-9]{1,16}[.][0-9]{2}$'
    THEN PERFORM erp_pspr_fail('Exact allocation requires each revision and kopeck amount'); END IF;
   END LOOP;
   IF (SELECT count(DISTINCT value->'revision_id') FROM jsonb_array_elements(f#>'{allocation,revisions}'))
      <> jsonb_array_length(f#>'{allocation,revisions}')
     OR (SELECT sum((value->>'principal')::numeric) FROM jsonb_array_elements(f#>'{allocation,revisions}'))<=0
    THEN PERFORM erp_pspr_fail('Duplicate or empty reviewed allocation'); END IF;
  END IF;
"""

_BATCH = r""" IF NOT EXISTS (
   SELECT 1 FROM payroll_psp_recovery_evidence a JOIN payroll_psp_documents doc
     ON doc.company_id=a.company_id AND doc.employee_id=a.employee_id AND doc.id=a.document_id
   WHERE a.company_id=e.company_id AND a.employee_id=e.employee_id AND a.kind='collection_authority'
     AND a.id=(e.source_snapshot#>>'{income,authority,id}')::integer
     AND doc.received_on<=e.occurred_on AND (doc.valid_from IS NULL OR doc.valid_from<=e.occurred_on)
     AND (doc.valid_to IS NULL OR e.occurred_on<=doc.valid_to)
     AND (a.facts->>'applicable_from')::date<=e.occurred_on
     AND (a.facts->>'applicable_to' IS NULL OR e.occurred_on<=(a.facts->>'applicable_to')::date))
 THEN PERFORM erp_pspr_fail('Collection authority document does not cover payment date'); END IF;
 IF EXISTS (SELECT 1 FROM payroll_disbursements d JOIN payroll_insurance_funding f
    ON f.company_id=d.company_id AND f.bank_account_id=d.bank_account_id
    WHERE d.company_id=e.company_id AND d.id=e.disbursement_id) THEN
  PERFORM erp_pspr_fail('Insurer special account cannot settle payroll recovery');
 END IF;
 IF reviewed_split IS NOT NULL AND NOT (target_count>1 AND includes_current) THEN
  PERFORM erp_pspr_fail('Reviewed split cannot be applied to another income');
 END IF;
 IF target_count>1 AND includes_current THEN
  IF c.kind IS DISTINCT FROM 'pcu_169_4_4' OR e.penalty_amount<>0 OR reviewed_split IS NULL
    OR reviewed_split->'case_id' IS DISTINCT FROM to_jsonb(e.case_id)
    OR reviewed_split->'income_calculation_id' IS DISTINCT FROM to_jsonb(e.income_calculation_id)
    OR reviewed_split->'collection_date' IS DISTINCT FROM to_jsonb(e.occurred_on)
    OR jsonb_array_length(reviewed_split->'revisions') IS DISTINCT FROM target_count
    OR EXISTS (SELECT 1 FROM jsonb_array_elements(e.source_snapshot->'prior_events') ev
       WHERE ev->>'kind'='withholding' AND (ev->>'principal_amount')::numeric>0
         AND NOT EXISTS (SELECT 1 FROM jsonb_array_elements(e.source_snapshot->'prior_events') rev
            WHERE rev->>'kind'='reversal' AND rev->>'reverses_id'=ev->>'id'))
  THEN PERFORM erp_pspr_fail('Reviewed mixed allocation missing, stale or previously consumed');END IF;
  FOR row IN SELECT value FROM jsonb_array_elements(batch_targets) LOOP
   SELECT (value->>'principal')::numeric INTO split_amount FROM jsonb_array_elements(reviewed_split->'revisions')
    WHERE value->'revision_id'=row->'revision_id';
   IF split_amount IS NULL OR split_amount<0 OR split_amount>(row->>'principal_assessed')::numeric THEN
    PERFORM erp_pspr_fail('Reviewed split exceeds or omits a specific revised tax');
   END IF;
   split_total:=split_total+split_amount;
   IF (row->>'same_income')::boolean THEN split_own:=split_own+split_amount; END IF;
   attributed:=attributed||jsonb_build_array(row||jsonb_build_object('principal_collected',erp_pspr_money(split_amount)));
  END LOOP;
  IF split_total IS DISTINCT FROM e.principal_amount THEN PERFORM erp_pspr_fail('Reviewed amounts differ from collection'); END IF;
  same_income:=true;
  target:=jsonb_build_object('scope','reviewed_mixed_earnings_v1','revisions',attributed,
    'principal_assessed',erp_pspr_money(batch_principal),'same_income',true,'own_principal',erp_pspr_money(split_own));
 ELSIF target_count>1 THEN
"""


def upgrade():
    evidence = _EVIDENCE.replace(
        "  IF NOT erp_psp_keys(f,ARRAY['kind','applicable_from'",
        _SCOPE + "  IF NOT erp_psp_keys(f-'allocation',ARRAY['kind','applicable_from'",
    )
    start = _PAID.index(" IF target_count>1 THEN")
    end = _PAID.index("  target:=jsonb_build_object('scope','other_earnings_batch_v1'", start)
    paid = (_PAID[:start] + _BATCH + _PAID[end:]).replace(
        "DECLARE batch_targets", "DECLARE reviewed_split jsonb:=e.source_snapshot#>'{income,authority,facts,allocation}';"
        " split_total numeric:=0; split_own numeric:=0; split_amount numeric; attributed jsonb:='[]'; batch_targets",
    ).replace("own:=CASE WHEN same_income THEN", "own:=CASE WHEN target_count>1 AND includes_current THEN split_own WHEN same_income THEN")
    if _SCOPE not in evidence or 'THEN split_own WHEN' not in paid:
        raise RuntimeError('Missing reviewed allocation guard')
    op.execute(evidence)
    op.execute(paid)


def downgrade():
    op.execute("LOCK TABLE payroll_psp_recovery_evidence, payroll_psp_recovery_events IN ACCESS EXCLUSIVE MODE")
    op.execute("""DO $$ BEGIN
      IF EXISTS(SELECT 1 FROM payroll_psp_recovery_evidence WHERE kind='collection_authority' AND facts ? 'allocation')
      OR EXISTS(SELECT 1 FROM payroll_psp_recovery_events
                WHERE source_snapshot#>>'{paid_income,debt_target,scope}'='reviewed_mixed_earnings_v1')
      THEN RAISE EXCEPTION 'Cannot remove retained mixed principal attribution' USING ERRCODE='23514';
      END IF;
    END $$;""")
    op.execute(_PAID)
    op.execute(_EVIDENCE)

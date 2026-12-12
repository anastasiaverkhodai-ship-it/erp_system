"""Verify the annual PSP remainder and bind the actual final payroll settlement."""
from alembic import op

revision = 'p13annual261212'
down_revision = 'p13advrec261212'
branch_labels = None
depends_on = None

_BEFORE = r"""CREATE OR REPLACE FUNCTION erp_pspr_event_insert() RETURNS trigger LANGUAGE plpgsql AS $$
DECLARE c payroll_psp_recovery_cases%ROWTYPE; r payroll_psp_recovery_reviews%ROWTYPE; prior jsonb; e payroll_psp_recovery_evidence%ROWTYPE;
 original payroll_psp_recovery_events%ROWTYPE; payload jsonb; item jsonb; f jsonb; remaining jsonb; seen_count integer;
BEGIN
 IF NEW.kind='taxpayer_payment' THEN PERFORM erp_pspr_fail('Actual personal budget receipt requires coordinated native PIT allocation before financial application');END IF;
 PERFORM id FROM companies WHERE id=NEW.company_id FOR UPDATE;NEW.creation_xid:=txid_current();
 SELECT * INTO c FROM payroll_psp_recovery_cases WHERE company_id=NEW.company_id AND id=NEW.case_id;
 SELECT * INTO r FROM payroll_psp_recovery_reviews WHERE company_id=NEW.company_id AND case_id=NEW.case_id;
 IF c.id IS NULL OR r.id IS NULL OR c.employee_id<>NEW.employee_id OR NEW.occurred_on<c.assessed_on OR NOT EXISTS(SELECT 1 FROM journal_entries WHERE company_id=NEW.company_id AND id=r.recognition_journal_id AND status='posted' AND entry_date<=NEW.occurred_on) THEN PERFORM erp_pspr_fail('Actual independently reviewed recognition required before recovery event'); END IF;
 payload:=NEW.source_snapshot->'payload';
 IF (payload->>'case_id')::integer IS DISTINCT FROM c.id OR payload->>'request_key' IS DISTINCT FROM NEW.request_key OR NEW.fingerprint IS DISTINCT FROM erp_psp_digest(payload) OR NEW.source_sha256 IS DISTINCT FROM erp_psp_digest(NEW.source_snapshot) THEN PERFORM erp_pspr_fail('Immutable recovery event request/source hash mismatch'); END IF;
 PERFORM erp_pspr_snapshot('payroll_psp_recovery_cases',NEW.company_id,NEW.source_snapshot->'case');
 PERFORM erp_pspr_snapshot('payroll_psp_recovery_reviews',NEW.company_id,NEW.source_snapshot->'review');
 SELECT count(*) INTO seen_count FROM payroll_psp_recovery_events WHERE company_id=NEW.company_id AND case_id=NEW.case_id;
 IF seen_count<>jsonb_array_length(NEW.source_snapshot->'prior_events') OR seen_count<>(SELECT count(DISTINCT value->>'id') FROM jsonb_array_elements(NEW.source_snapshot->'prior_events')) OR EXISTS(SELECT 1 FROM payroll_psp_recovery_events WHERE company_id=NEW.company_id AND case_id=NEW.case_id AND occurred_on>NEW.occurred_on) THEN PERFORM erp_pspr_fail('Recovery event must preserve exact existing chronology'); END IF;
 FOR item IN SELECT value FROM jsonb_array_elements(NEW.source_snapshot->'prior_events') LOOP
  PERFORM erp_pspr_snapshot('payroll_psp_recovery_events',NEW.company_id,item);
  IF (item->>'case_id')::integer<>c.id THEN PERFORM erp_pspr_fail('Recovery chronology contains another case'); END IF;
 END LOOP;
 remaining:=erp_pspr_position(c.id,c.company_id,NEW.occurred_on);
 IF NEW.kind<>'reversal' AND (NEW.principal_amount>(remaining->>'principal_outstanding')::numeric OR NEW.penalty_amount>(remaining->>'penalty_outstanding')::numeric) THEN PERFORM erp_pspr_fail('Recovery event exceeds actual outstanding debt'); END IF;
 IF NEW.kind='withholding' THEN
  IF NEW.source_snapshot->>'schema'<>'psp-recovery-withholding-source-v1' OR (payload->>'income_calculation_id')::integer IS DISTINCT FROM NEW.income_calculation_id OR (payload->>'collection_date')::date IS DISTINCT FROM NEW.occurred_on
  OR (payload->>'principal')::numeric IS DISTINCT FROM NEW.principal_amount OR (payload->>'penalty')::numeric IS DISTINCT FROM NEW.penalty_amount THEN PERFORM erp_pspr_fail('Actual salary collection source mismatch'); END IF;
  PERFORM erp_pspr_lock_draft_journal(NEW.journal_entry_id,NEW.company_id,NEW.created_by,NEW.occurred_on);
  PERFORM erp_pspr_income_check(NEW);
  PERFORM erp_pspr_paid_source_check(NEW);
 ELSE
  SELECT * INTO e FROM payroll_psp_recovery_evidence WHERE company_id=NEW.company_id AND employee_id=NEW.employee_id AND id=NEW.evidence_id;
  IF e.id IS NULL OR (payload->>'evidence_id')::integer IS DISTINCT FROM e.id THEN PERFORM erp_pspr_fail('Actual independently verified external recovery event required'); END IF;
  PERFORM erp_pspr_evidence_check(e);PERFORM erp_pspr_snapshot('payroll_psp_recovery_evidence',NEW.company_id,NEW.source_snapshot->'evidence');f:=e.facts;
  IF NEW.kind='reversal' THEN
   SELECT * INTO original FROM payroll_psp_recovery_events WHERE company_id=NEW.company_id AND case_id=NEW.case_id AND id=NEW.reverses_id;
   IF e.kind<>'event_reversal' OR original.id IS NULL OR original.kind='reversal' OR (f->>'event_id')::integer<>original.id OR f->>'original_source_sha256' IS DISTINCT FROM original.source_sha256
   OR (f->>'reversed_on')::date IS DISTINCT FROM NEW.occurred_on OR original.occurred_on>NEW.occurred_on OR (original.principal_amount,original.penalty_amount) IS DISTINCT FROM (NEW.principal_amount,NEW.penalty_amount)
   OR EXISTS(SELECT 1 FROM payroll_psp_recovery_events WHERE company_id=NEW.company_id AND reverses_id=original.id) THEN PERFORM erp_pspr_fail('Exact independently documented reversal required'); END IF;
   PERFORM erp_pspr_snapshot('payroll_psp_recovery_events',NEW.company_id,NEW.source_snapshot->'original');
  ELSE
   IF (f->>'case_id')::integer IS DISTINCT FROM c.id OR (f->>'principal')::numeric IS DISTINCT FROM NEW.principal_amount OR (f->>'penalty')::numeric IS DISTINCT FROM NEW.penalty_amount THEN PERFORM erp_pspr_fail('External financial evidence must identify exact case and amounts'); END IF;
   IF NEW.kind='taxpayer_payment' THEN
    IF e.kind<>'personal_repayment' OR (f->>'paid_on')::date IS DISTINCT FROM NEW.occurred_on THEN PERFORM erp_pspr_fail('Actual personal budget payment missing'); END IF;
    IF NEW.principal_amount+(SELECT coalesce(sum(principal_amount),0) FROM payroll_psp_recovery_events WHERE company_id=c.company_id AND case_id=c.id AND kind='taxpayer_payment' AND remaining->'active_event_ids' @> jsonb_build_array(id))>(remaining->>'annual_transfer_principal')::numeric
    OR NEW.penalty_amount+(SELECT coalesce(sum(penalty_amount),0) FROM payroll_psp_recovery_events WHERE company_id=c.company_id AND case_id=c.id AND kind='taxpayer_payment' AND remaining->'active_event_ids' @> jsonb_build_array(id))>(remaining->>'annual_transfer_penalty')::numeric THEN PERFORM erp_pspr_fail('Actual personal payment exceeds accepted annual employee liability'); END IF;
   ELSE
    IF e.kind<>'annual_declaration' OR (f->>'statement_received_on')::date IS DISTINCT FROM NEW.occurred_on OR (f->>'tax_year')::integer<>extract(year from c.assessed_on) THEN PERFORM erp_pspr_fail('Actual correct-year annual declaration required'); END IF;
    IF c.kind='pcu_169_4_4' AND NOT EXISTS(SELECT 1 FROM employment_contracts WHERE company_id=c.company_id AND employee_id=c.employee_id AND id=(f->>'termination_contract_id')::integer AND end_date BETWEEN c.assessed_on AND NEW.occurred_on) THEN PERFORM erp_pspr_fail('169.4.4 annual transfer requires genuine final employment settlement'); END IF;
   END IF;
  END IF;
 END IF;
 RETURN NEW;
END$$;"""

_SETTLEMENT = r"""CREATE FUNCTION erp_pspr_final_settlement(co integer, debt_id integer, termination_id integer)
RETURNS jsonb LANGUAGE plpgsql STABLE SECURITY INVOKER AS $$
DECLARE
  c payroll_psp_recovery_cases%ROWTYPE;
  terminal employment_contracts%ROWTYPE;
  last_period payroll_periods%ROWTYPE;
  scoped_contracts jsonb;
  basis jsonb;
  batch_member jsonb;
  final_member jsonb;
  revision jsonb;
  lines jsonb;
  incomes jsonb := '[]'::jsonb;
  total numeric := 0;
  income numeric;
  calc_id integer;
BEGIN
  SELECT * INTO c FROM payroll_psp_recovery_cases WHERE company_id=co AND id=debt_id;
  IF NOT FOUND OR c.kind<>'pcu_169_4_4' THEN RETURN NULL; END IF;
  SELECT * INTO terminal FROM employment_contracts
    WHERE company_id=co AND employee_id=c.employee_id AND id=termination_id AND status='ended';
  IF NOT FOUND OR terminal.end_date IS NULL OR terminal.end_date>c.assessed_on THEN RETURN NULL; END IF;
  -- Test all concurrent contracts with this employer at the historical cut-off.
  -- Cancelled contracts and genuinely later employment are outside this episode.
  IF EXISTS (SELECT 1 FROM employment_contracts ctr
    WHERE ctr.company_id=co AND ctr.employee_id=c.employee_id AND ctr.status<>'cancelled'
      AND ctr.start_date<=terminal.end_date
      AND (ctr.status<>'ended' OR ctr.end_date IS NULL OR ctr.end_date>terminal.end_date)) THEN
    RETURN NULL;
  END IF;
  SELECT jsonb_agg(jsonb_build_object('id',ctr.id,'start_date',ctr.start_date,'end_date',ctr.end_date,
    'status',ctr.status) ORDER BY ctr.id)
    INTO scoped_contracts FROM employment_contracts ctr
    WHERE ctr.company_id=co AND ctr.employee_id=c.employee_id AND ctr.status<>'cancelled'
      AND ctr.start_date<=terminal.end_date;
  SELECT * INTO last_period FROM payroll_periods
    WHERE company_id=co AND start_date=date_trunc('month',terminal.end_date)::date
      AND end_date=(date_trunc('month',terminal.end_date)+interval '1 month - 1 day')::date;
  IF NOT FOUND THEN RETURN NULL; END IF;
  FOR batch_member IN SELECT value FROM jsonb_array_elements(c.source_snapshot->'members') LOOP
    basis:=batch_member#>'{request,payload,recalculation_basis}';
    IF basis#>>'{command,trigger,kind}' IS DISTINCT FROM 'termination'
      OR (basis#>>'{command,trigger,employment_contract_id}')::integer IS DISTINCT FROM terminal.id
      OR (basis#>>'{command,trigger,through_month}')::date IS DISTINCT FROM last_period.start_date
      OR (basis#>>'{command,trigger,tax_year}')::integer IS DISTINCT FROM extract(year FROM terminal.end_date)::integer
      OR (basis->>'trigger_date')::date IS DISTINCT FROM terminal.end_date THEN
      RETURN NULL;
    END IF;
    IF (batch_member#>>'{request,payroll_period_id}')::integer=last_period.id THEN
      IF final_member IS NOT NULL THEN RETURN NULL; END IF;
      final_member:=batch_member;
    END IF;
  END LOOP;
  IF final_member IS NULL THEN RETURN NULL; END IF;
  -- Sum PIT bases before PSP, never net pay or employer contributions.
  -- Only accepted replacement calculations in the final reporting month count.
  FOR revision IN SELECT value FROM jsonb_array_elements(final_member->'revisions')
                 ORDER BY (value->>'replacement_calculation_id')::integer LOOP
    calc_id:=(revision->>'replacement_calculation_id')::integer;
    SELECT sum(l.base_amount+l.benefit_amount_applied),
           jsonb_agg(jsonb_build_object('id',l.id,'base',l.base_amount::text,
             'benefit',l.benefit_amount_applied::text) ORDER BY l.id)
      INTO income,lines
      FROM payroll_calculations pc JOIN employment_contracts ctr
        ON ctr.company_id=pc.company_id AND ctr.id=pc.employment_contract_id
      JOIN payroll_statutory_results sr ON sr.company_id=pc.company_id AND sr.payroll_calculation_id=pc.id
      JOIN payroll_statutory_result_lines l ON l.company_id=sr.company_id AND l.payroll_statutory_result_id=sr.id
      WHERE pc.company_id=co AND pc.id=calc_id AND pc.payroll_period_id=last_period.id
        AND ctr.employee_id=c.employee_id AND ctr.status='ended' AND ctr.end_date<=terminal.end_date
        AND sr.currency_code='UAH' AND l.component='personal_income_tax';
    IF income IS NULL OR income<0 OR lines IS NULL THEN RETURN NULL; END IF;
    incomes:=incomes||jsonb_build_array(jsonb_build_object('calculation_id',calc_id,'pit',lines));
    total:=total+income;
  END LOOP;
  IF incomes='[]'::jsonb OR c.principal_amount<=total THEN RETURN NULL; END IF;
  RETURN jsonb_build_object('schema','psp-final-settlement-v1','contract_id',terminal.id,
    'ended_on',terminal.end_date,'period_id',last_period.id,'contracts',scoped_contracts,
    'incomes',incomes,'taxable_income',total::text);
END $$;"""

_AFTER = r"""CREATE OR REPLACE FUNCTION erp_pspr_event_insert() RETURNS trigger LANGUAGE plpgsql AS $$
DECLARE c payroll_psp_recovery_cases%ROWTYPE; r payroll_psp_recovery_reviews%ROWTYPE; prior jsonb; e payroll_psp_recovery_evidence%ROWTYPE;
 original payroll_psp_recovery_events%ROWTYPE; payload jsonb; item jsonb; f jsonb; remaining jsonb; seen_count integer; settlement jsonb;
BEGIN
 IF NEW.kind='taxpayer_payment' THEN PERFORM erp_pspr_fail('Actual personal budget receipt requires coordinated native PIT allocation before financial application');END IF;
 PERFORM id FROM companies WHERE id=NEW.company_id FOR UPDATE;NEW.creation_xid:=txid_current();
 SELECT * INTO c FROM payroll_psp_recovery_cases WHERE company_id=NEW.company_id AND id=NEW.case_id;
 SELECT * INTO r FROM payroll_psp_recovery_reviews WHERE company_id=NEW.company_id AND case_id=NEW.case_id;
 IF c.id IS NULL OR r.id IS NULL OR c.employee_id<>NEW.employee_id OR NEW.occurred_on<c.assessed_on OR NOT EXISTS(SELECT 1 FROM journal_entries WHERE company_id=NEW.company_id AND id=r.recognition_journal_id AND status='posted' AND entry_date<=NEW.occurred_on) THEN PERFORM erp_pspr_fail('Actual independently reviewed recognition required before recovery event'); END IF;
 payload:=NEW.source_snapshot->'payload';
 IF (payload->>'case_id')::integer IS DISTINCT FROM c.id OR payload->>'request_key' IS DISTINCT FROM NEW.request_key OR NEW.fingerprint IS DISTINCT FROM erp_psp_digest(payload) OR NEW.source_sha256 IS DISTINCT FROM erp_psp_digest(NEW.source_snapshot) THEN PERFORM erp_pspr_fail('Immutable recovery event request/source hash mismatch'); END IF;
 PERFORM erp_pspr_snapshot('payroll_psp_recovery_cases',NEW.company_id,NEW.source_snapshot->'case');
 PERFORM erp_pspr_snapshot('payroll_psp_recovery_reviews',NEW.company_id,NEW.source_snapshot->'review');
 SELECT count(*) INTO seen_count FROM payroll_psp_recovery_events WHERE company_id=NEW.company_id AND case_id=NEW.case_id;
 IF seen_count<>jsonb_array_length(NEW.source_snapshot->'prior_events') OR seen_count<>(SELECT count(DISTINCT value->>'id') FROM jsonb_array_elements(NEW.source_snapshot->'prior_events')) OR EXISTS(SELECT 1 FROM payroll_psp_recovery_events WHERE company_id=NEW.company_id AND case_id=NEW.case_id AND occurred_on>NEW.occurred_on) THEN PERFORM erp_pspr_fail('Recovery event must preserve exact existing chronology'); END IF;
 FOR item IN SELECT value FROM jsonb_array_elements(NEW.source_snapshot->'prior_events') LOOP
  PERFORM erp_pspr_snapshot('payroll_psp_recovery_events',NEW.company_id,item);
  IF (item->>'case_id')::integer<>c.id THEN PERFORM erp_pspr_fail('Recovery chronology contains another case'); END IF;
 END LOOP;
 remaining:=erp_pspr_position(c.id,c.company_id,NEW.occurred_on);
 IF NEW.kind<>'reversal' AND (NEW.principal_amount>(remaining->>'principal_outstanding')::numeric OR NEW.penalty_amount>(remaining->>'penalty_outstanding')::numeric) THEN PERFORM erp_pspr_fail('Recovery event exceeds actual outstanding debt'); END IF;
 IF NEW.kind='withholding' THEN
  IF (remaining->>'annual_transfer_principal')::numeric>0 OR (remaining->>'annual_transfer_penalty')::numeric>0 THEN
   PERFORM erp_pspr_fail('Active annual disclosure requires reconciliation before further salary collection');
  END IF;
  IF NEW.source_snapshot->>'schema'<>'psp-recovery-withholding-source-v1' OR (payload->>'income_calculation_id')::integer IS DISTINCT FROM NEW.income_calculation_id OR (payload->>'collection_date')::date IS DISTINCT FROM NEW.occurred_on
  OR (payload->>'principal')::numeric IS DISTINCT FROM NEW.principal_amount OR (payload->>'penalty')::numeric IS DISTINCT FROM NEW.penalty_amount THEN PERFORM erp_pspr_fail('Actual salary collection source mismatch'); END IF;
  PERFORM erp_pspr_lock_draft_journal(NEW.journal_entry_id,NEW.company_id,NEW.created_by,NEW.occurred_on);
  PERFORM erp_pspr_income_check(NEW);
  PERFORM erp_pspr_paid_source_check(NEW);
 ELSE
  SELECT * INTO e FROM payroll_psp_recovery_evidence WHERE company_id=NEW.company_id AND employee_id=NEW.employee_id AND id=NEW.evidence_id;
  IF e.id IS NULL OR (payload->>'evidence_id')::integer IS DISTINCT FROM e.id THEN PERFORM erp_pspr_fail('Actual independently verified external recovery event required'); END IF;
  PERFORM erp_pspr_evidence_check(e);PERFORM erp_pspr_snapshot('payroll_psp_recovery_evidence',NEW.company_id,NEW.source_snapshot->'evidence');f:=e.facts;
  IF NEW.kind='reversal' THEN
   SELECT * INTO original FROM payroll_psp_recovery_events WHERE company_id=NEW.company_id AND case_id=NEW.case_id AND id=NEW.reverses_id;
   IF e.kind<>'event_reversal' OR original.id IS NULL OR original.kind='reversal' OR (f->>'event_id')::integer<>original.id OR f->>'original_source_sha256' IS DISTINCT FROM original.source_sha256
   OR (f->>'reversed_on')::date IS DISTINCT FROM NEW.occurred_on OR original.occurred_on>NEW.occurred_on OR (original.principal_amount,original.penalty_amount) IS DISTINCT FROM (NEW.principal_amount,NEW.penalty_amount)
   OR EXISTS(SELECT 1 FROM payroll_psp_recovery_events WHERE company_id=NEW.company_id AND reverses_id=original.id) THEN PERFORM erp_pspr_fail('Exact independently documented reversal required'); END IF;
   PERFORM erp_pspr_snapshot('payroll_psp_recovery_events',NEW.company_id,NEW.source_snapshot->'original');
  ELSE
   IF (f->>'case_id')::integer IS DISTINCT FROM c.id OR (f->>'principal')::numeric IS DISTINCT FROM NEW.principal_amount OR (f->>'penalty')::numeric IS DISTINCT FROM NEW.penalty_amount THEN PERFORM erp_pspr_fail('External financial evidence must identify exact case and amounts'); END IF;
   IF NEW.kind='taxpayer_payment' THEN
    IF e.kind<>'personal_repayment' OR (f->>'paid_on')::date IS DISTINCT FROM NEW.occurred_on THEN PERFORM erp_pspr_fail('Actual personal budget payment missing'); END IF;
    IF NEW.principal_amount+(SELECT coalesce(sum(principal_amount),0) FROM payroll_psp_recovery_events WHERE company_id=c.company_id AND case_id=c.id AND kind='taxpayer_payment' AND remaining->'active_event_ids' @> jsonb_build_array(id))>(remaining->>'annual_transfer_principal')::numeric
    OR NEW.penalty_amount+(SELECT coalesce(sum(penalty_amount),0) FROM payroll_psp_recovery_events WHERE company_id=c.company_id AND case_id=c.id AND kind='taxpayer_payment' AND remaining->'active_event_ids' @> jsonb_build_array(id))>(remaining->>'annual_transfer_penalty')::numeric THEN PERFORM erp_pspr_fail('Actual personal payment exceeds accepted annual employee liability'); END IF;
   ELSE
    IF e.kind<>'annual_declaration' OR (f->>'statement_received_on')::date IS DISTINCT FROM NEW.occurred_on
       OR (f->>'tax_year')::integer IS DISTINCT FROM 2026
       OR NEW.occurred_on<=make_date((f->>'tax_year')::integer,12,31)
       OR NEW.source_snapshot->>'schema' IS DISTINCT FROM 'psp-recovery-annual-disclosure-v2'
       OR NEW.source_snapshot->'document' IS DISTINCT FROM e.source_snapshot
       OR NOT EXISTS (SELECT 1 FROM payroll_psp_documents d WHERE d.company_id=c.company_id
         AND d.employee_id=c.employee_id AND d.id=e.document_id AND d.issued_on>make_date((f->>'tax_year')::integer,12,31)
         AND NEW.occurred_on<=d.received_on) THEN
      PERFORM erp_pspr_fail('Actual completed-year declaration and dated documentary source required');
    END IF;
    IF (remaining->>'annual_transfer_principal')::numeric IS DISTINCT FROM 0::numeric
       OR (remaining->>'annual_transfer_penalty')::numeric IS DISTINCT FROM 0::numeric
       OR NEW.principal_amount IS DISTINCT FROM (remaining->>'principal_outstanding')::numeric
       OR NEW.penalty_amount IS DISTINCT FROM (remaining->>'penalty_outstanding')::numeric THEN
      PERFORM erp_pspr_fail('Annual transfer must disclose exact untransferred outstanding principal and penalty');
    END IF;
    IF c.kind='pcu_169_4_4' THEN
      settlement:=erp_pspr_final_settlement(c.company_id,c.id,(f->>'termination_contract_id')::integer);
      IF settlement IS NULL OR NEW.penalty_amount<>0
        OR extract(year FROM (settlement->>'ended_on')::date)::integer IS DISTINCT FROM (f->>'tax_year')::integer
        OR NEW.source_snapshot->'final_settlement' IS DISTINCT FROM settlement THEN
        PERFORM erp_pspr_fail('169.4.4 requires the verified employer-wide final taxable income shortfall');
      END IF;
    ELSIF c.kind<>'pcu_169_2_4' OR f->'termination_contract_id' IS DISTINCT FROM 'null'::jsonb
      OR NEW.source_snapshot->'final_settlement' IS DISTINCT FROM 'null'::jsonb
      OR (f->>'tax_year')::integer IS DISTINCT FROM extract(year FROM c.assessed_on)::integer THEN
      PERFORM erp_pspr_fail('Violation declaration cannot invent an employment termination or change assessment year');
    END IF;
   END IF;
  END IF;
 END IF;
 RETURN NEW;
END$$;"""

def upgrade():
    op.execute(_SETTLEMENT)
    op.execute(_AFTER)


def downgrade():
    op.execute('LOCK TABLE payroll_psp_recovery_events IN ACCESS EXCLUSIVE MODE')
    op.execute("""DO $$ BEGIN
      IF EXISTS(SELECT 1 FROM payroll_psp_recovery_events
        WHERE source_snapshot->>'schema'='psp-recovery-annual-disclosure-v2') THEN
        RAISE EXCEPTION 'Cannot remove retained PSP annual disclosure history' USING ERRCODE='23514';
      END IF;
    END $$;""")
    op.execute(_BEFORE)
    op.execute('DROP FUNCTION erp_pspr_final_settlement(integer,integer,integer)')

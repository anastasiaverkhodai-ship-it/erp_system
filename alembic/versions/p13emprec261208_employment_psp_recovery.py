"""Tie positive old PIT changes to independently reviewed employment recovery.

Preserve prior validators by name. No changes to permissions, tables, old
signed records or the attribution of income from the newly added employment.
"""
from alembic import op

revision = 'p13emprec261208'
down_revision = 'p13recbatch261212'
branch_labels = None
depends_on = None

_BASIS = r"""CREATE FUNCTION erp_employment_recovery_basis(req payroll_employment_expansion_requests) RETURNS jsonb
LANGUAGE plpgsql AS $$
DECLARE
    actual payroll_psp_recovery_evidence%ROWTYPE;
    authority payroll_psp_recovery_evidence%ROWTYPE;
    supplied jsonb := req.payload->'recovery_basis';
    assessed date := (req.payload->>'correction_date')::date;
    employer text;
    old_pit numeric;
BEGIN
    SELECT 'UA:' || edrpou INTO employer FROM companies WHERE id=req.company_id;
    SELECT * INTO actual FROM payroll_psp_recovery_evidence
      WHERE company_id=req.company_id AND employee_id=req.employee_id AND kind='actual_withholding'
        AND id=(supplied#>>'{actual_withholding_evidence_ids,0}')::integer;
    SELECT * INTO authority FROM payroll_psp_recovery_evidence
      WHERE company_id=req.company_id AND employee_id=req.employee_id AND kind='collection_authority'
        AND id=(supplied->>'authority_evidence_id')::integer;
    IF actual.id IS NULL OR authority.id IS NULL OR employer IS NULL OR assessed IS NULL
       OR supplied IS DISTINCT FROM jsonb_build_object(
            'actual_withholding_evidence_ids',jsonb_build_array(actual.id),'authority_evidence_id',authority.id)
       OR ((req.source_snapshot#>>'{psp_claim_context,restoration}') IS NULL AND EXISTS(
          SELECT 1 FROM jsonb_array_elements(req.source_snapshot#>'{psp_claim_context,lifecycle_events}') ev
          WHERE ev->>'kind'='verified_169_2_4_violation')) THEN
        PERFORM erp_pspr_fail('Actual employment withholding and authority must cover an ordinary recalculation');
    END IF;
    PERFORM erp_pspr_evidence_check(actual);
    PERFORM erp_pspr_evidence_check(authority);
    SELECT sum((item#>>'{financial,personal_income_tax}')::numeric) INTO old_pit
      FROM jsonb_array_elements(req.source_snapshot->'old_sources') item;
    IF old_pit IS NULL OR actual.facts->>'issuer_employer_key' IS DISTINCT FROM employer
       OR (actual.facts->>'payroll_period_id')::integer IS DISTINCT FROM req.payroll_period_id
       OR (actual.facts->>'actual_pit_withheld')::numeric IS DISTINCT FROM old_pit
       OR (SELECT jsonb_agg(value::integer ORDER BY value::integer)
             FROM jsonb_array_elements_text(actual.facts->'original_calculation_ids'))
             IS DISTINCT FROM req.source_snapshot->'old_calculation_ids'
       OR EXISTS(SELECT 1 FROM jsonb_array_elements(actual.facts->'source_transaction_references') t
                 WHERE jsonb_typeof(t) IS DISTINCT FROM 'string' OR length(trim(t#>>'{}'))=0)
       OR (actual.facts->>'withholding_date')::date>assessed
       OR (authority.facts->>'applicable_from')::date>assessed
       OR (authority.facts->>'applicable_to')::date<assessed
       OR EXISTS(SELECT 1 FROM payroll_psp_documents
                    WHERE company_id=req.company_id AND id IN (actual.document_id,authority.document_id)
                      AND received_on>assessed) THEN
        PERFORM erp_pspr_fail('Documentary employment recovery source does not match old payroll, employer or dates');
    END IF;
    RETURN jsonb_build_object('schema','employment-recovery-basis-v1','employer_key',employer,
        'actual_withholding',jsonb_build_object('id',actual.id,'fingerprint',actual.fingerprint,'source_sha256',actual.source_sha256),
        'authority',jsonb_build_object('id',authority.id,'fingerprint',authority.fingerprint,'source_sha256',authority.source_sha256));
END$$;"""

_SOURCE = r"""CREATE FUNCTION erp_employment_source(req payroll_employment_expansion_requests, current_scope boolean) RETURNS void
LANGUAGE plpgsql AS $$
DECLARE prior payroll_employment_expansion_requests%ROWTYPE;
BEGIN
    IF NOT (req.payload ? 'recovery_basis') THEN
        IF req.source_snapshot ? 'recovery_basis' THEN
            PERFORM erp_pspr_fail('Employment source contains unauthorized recovery references');
        END IF;
        PERFORM erp_employment_source_v1(req,current_scope);
        RETURN;
    END IF;
    IF req.fingerprint IS DISTINCT FROM erp_psp_digest(req.payload)
       OR req.source_sha256 IS DISTINCT FROM erp_psp_digest(req.source_snapshot)
       OR req.source_snapshot->>'schema' IS DISTINCT FROM 'payroll-employment-expansion-source-v2' THEN
        PERFORM erp_pspr_fail('Employment recovery requires exact versioned source and payload hashes');
    END IF;
    -- The prior validator still reconstructs every ordinary field and source.
    prior:=req;
    prior.payload:=req.payload-'recovery_basis';
    prior.source_snapshot:=(req.source_snapshot-'recovery_basis') ||
        jsonb_build_object('schema','payroll-employment-expansion-source-v1');
    prior.fingerprint:=erp_psp_digest(prior.payload);
    prior.source_sha256:=erp_psp_digest(prior.source_snapshot);
    PERFORM erp_employment_source_v1(prior,current_scope);
    IF req.source_snapshot->'recovery_basis' IS DISTINCT FROM erp_employment_recovery_basis(req) THEN
        PERFORM erp_pspr_fail('Employment recovery documentary source mismatch');
    END IF;
END$$;"""

_CASE = r"""CREATE FUNCTION erp_pspr_case_check(c payroll_psp_recovery_cases) RETURNS void
LANGUAGE plpgsql AS $$
DECLARE
    req payroll_employment_expansion_requests%ROWTYPE;
    rev payroll_employment_expansion_reviews%ROWTYPE;
    app payroll_sick_correction_applications%ROWTYPE;
    correction payroll_sick_payroll_revisions%ROWTYPE;
    basis jsonb;
    expected jsonb;
    member jsonb;
    item jsonb;
    before_amounts jsonb;
    after_amounts jsonb;
    ids jsonb:='[]';
    total numeric:=0;
    idx integer:=0;
BEGIN
    IF c.payload->>'source_kind' IS DISTINCT FROM 'employment_expansion' THEN
        PERFORM erp_pspr_case_check_v1(c);
        RETURN;
    END IF;
    SELECT * INTO req FROM payroll_employment_expansion_requests
       WHERE company_id=c.company_id AND employee_id=c.employee_id AND id=(c.payload->>'employment_expansion_request_id')::integer;
    SELECT * INTO rev FROM payroll_employment_expansion_reviews
       WHERE company_id=c.company_id AND request_id=req.id;
    SELECT * INTO app FROM payroll_sick_correction_applications
       WHERE company_id=c.company_id AND id=rev.application_id;
    IF req.id IS NULL OR rev.id IS NULL OR app.id IS NULL OR rev.reviewed_by=req.created_by
       OR rev.creation_xid<>txid_current() OR rev.reviewed_fingerprint IS DISTINCT FROM req.fingerprint
       OR rev.reviewed_source_sha256 IS DISTINCT FROM req.source_sha256
       OR c.created_by<>req.created_by OR c.kind<>'pcu_169_4_4' OR c.penalty_amount<>0
       OR req.source_snapshot->>'schema' IS DISTINCT FROM 'payroll-employment-expansion-source-v2'
       OR app.source_kind<>'employment' OR app.created_by<>req.created_by
       OR app.request_fingerprint IS DISTINCT FROM req.fingerprint OR c.assessed_on<>app.correction_date
       OR c.assessed_on IS DISTINCT FROM (req.payload->>'correction_date')::date
       OR c.request_key IS DISTINCT FROM 'employment-recovery:'||req.id::text
       OR c.fingerprint IS DISTINCT FROM erp_psp_digest(c.payload)
       OR c.source_sha256 IS DISTINCT FROM erp_psp_digest(c.source_snapshot) THEN
        PERFORM erp_pspr_fail('Employment recovery requires its exact independently reviewed native application');
    END IF;
    basis:=erp_employment_recovery_basis(req);
    expected:=jsonb_build_object('kind','pcu_169_4_4','source_kind','employment_expansion',
        'employment_expansion_request_id',req.id,'employee_id',req.employee_id,'assessed_on',c.assessed_on,
        'reason',req.payload->'reason','request_key',c.request_key) || (req.payload->'recovery_basis');
    IF c.payload IS DISTINCT FROM expected OR req.source_snapshot->'recovery_basis' IS DISTINCT FROM basis THEN
        PERFORM erp_pspr_fail('Employment debt may only use the exact documentary command supplied by the requester');
    END IF;
    member:=c.source_snapshot#>'{members,0}';
    IF jsonb_typeof(member->'revisions') IS DISTINCT FROM 'array' THEN
        PERFORM erp_pspr_fail('Complete native old employment revision membership required');
    END IF;
    FOR correction IN SELECT * FROM payroll_sick_payroll_revisions
        WHERE company_id=c.company_id AND application_id=app.id ORDER BY original_calculation_id LOOP
        item:=member->'revisions'->idx;
        PERFORM erp_pspr_snapshot('payroll_sick_payroll_revisions',c.company_id,item);
        IF (item->>'id')::integer IS DISTINCT FROM correction.id
           OR EXISTS(SELECT 1 FROM payroll_psp_recovery_cases other
             CROSS JOIN LATERAL jsonb_array_elements(other.source_snapshot->'members') m
             CROSS JOIN LATERAL jsonb_array_elements(m->'revisions') r
             WHERE other.company_id=c.company_id AND other.id<>c.id AND (r->>'id')::integer=correction.id) THEN
            PERFORM erp_pspr_fail('Unrelated or previously assessed employment revision');
        END IF;
        before_amounts:=erp_tax_policy_financial(correction.original_calculation_id,c.company_id);
        after_amounts:=erp_tax_policy_financial(correction.replacement_calculation_id,c.company_id);
        IF erp_tax_policy_money(correction.original_financial::jsonb) IS DISTINCT FROM before_amounts
           OR erp_tax_policy_money(correction.replacement_financial::jsonb) IS DISTINCT FROM after_amounts
           OR (before_amounts-ARRAY['personal_income_tax','net','employer_contribution'])
              IS DISTINCT FROM (after_amounts-ARRAY['personal_income_tax','net','employer_contribution'])
           OR (after_amounts->>'net')::numeric-(before_amounts->>'net')::numeric IS DISTINCT FROM
              (before_amounts->>'personal_income_tax')::numeric-(after_amounts->>'personal_income_tax')::numeric THEN
            PERFORM erp_pspr_fail('Employee debt must reconcile exactly to old PIT and net changes');
        END IF;
        total:=total+(after_amounts->>'personal_income_tax')::numeric-(before_amounts->>'personal_income_tax')::numeric;
        ids:=ids||jsonb_build_array(correction.original_calculation_id);
        idx:=idx+1;
    END LOOP;
    IF idx=0 OR jsonb_array_length(member->'revisions')<>idx
       OR ids IS DISTINCT FROM req.source_snapshot->'old_calculation_ids'
       OR total<=0 OR total IS DISTINCT FROM c.principal_amount THEN
        PERFORM erp_pspr_fail('Employment recovery must assess the complete old payroll PIT difference exactly once');
    END IF;
    expected:=jsonb_build_object('schema','psp-recovery-case-source-v2','source_kind','employment_expansion',
       'company_id',c.company_id,'employee_id',req.employee_id,'employer_key',basis->'employer_key',
       'members',jsonb_build_array(jsonb_build_object(
          'request',jsonb_build_object('id',req.id,'payroll_period_id',req.payroll_period_id,
                'fingerprint',req.fingerprint,'source_sha256',req.source_sha256),
          'review',jsonb_build_object('id',rev.id,'reviewed_by',rev.reviewed_by,
                'application_id',app.id,'output_members',rev.output_members),
          'revisions',member->'revisions')),
       'recovery_basis',basis,'claim_context',NULL,'violation_ids','[]'::jsonb,
       'principal',trim_scale(total)::text,'penalty','0','assessed_on',c.assessed_on);
    IF c.source_snapshot IS DISTINCT FROM expected THEN
        PERFORM erp_pspr_fail('Employment recovery source differs from the independently reviewed old payroll');
    END IF;
END$$;"""

_SETTLEMENT = r"""CREATE FUNCTION erp_pspr_settlement_context(co integer, emp integer, on_day date, payout_id integer) RETURNS void
LANGUAGE plpgsql AS $$
DECLARE batch record;
BEGIN
    PERFORM erp_pspr_settlement_context_v1(co,emp,on_day,payout_id);
    FOR batch IN
        SELECT v.id FROM payroll_employment_expansion_requests q
        JOIN payroll_employment_expansion_reviews v ON v.company_id=q.company_id AND v.request_id=q.id
        JOIN payroll_sick_correction_applications a ON a.company_id=v.company_id AND a.id=v.application_id
        JOIN payroll_sick_payroll_revisions r ON r.company_id=a.company_id AND r.application_id=a.id
        WHERE q.company_id=co AND q.employee_id=emp AND a.source_kind='employment' AND a.correction_date<=on_day
        GROUP BY v.id HAVING sum((r.replacement_financial->>'personal_income_tax')::numeric -
                                 (r.original_financial->>'personal_income_tax')::numeric)>0
    LOOP
        PERFORM erp_employment_recovery_link(co,batch.id,false);
    END LOOP;
END$$;"""

_LINK = r"""CREATE FUNCTION erp_employment_recovery_link(co integer, rid integer, same_tx boolean) RETURNS void
LANGUAGE plpgsql AS $$
DECLARE
    req payroll_employment_expansion_requests%ROWTYPE;
    rev payroll_employment_expansion_reviews%ROWTYPE;
    assessed payroll_psp_recovery_cases%ROWTYPE;
    approval payroll_psp_recovery_reviews%ROWTYPE;
    pit_delta numeric;
BEGIN
    SELECT * INTO rev FROM payroll_employment_expansion_reviews WHERE company_id=co AND id=rid;
    SELECT * INTO req FROM payroll_employment_expansion_requests WHERE company_id=co AND id=rev.request_id;
    SELECT sum((replacement_financial->>'personal_income_tax')::numeric -
               (original_financial->>'personal_income_tax')::numeric) INTO pit_delta
      FROM payroll_sick_payroll_revisions WHERE company_id=co AND application_id=rev.application_id;
    IF req.id IS NULL OR pit_delta IS NULL OR pit_delta<=0 OR NOT (req.payload ? 'recovery_basis') THEN
        PERFORM erp_pspr_fail('Employment debt requires a positive old payroll difference and actual withholding evidence');
    END IF;
    SELECT * INTO assessed FROM payroll_psp_recovery_cases
     WHERE company_id=co AND employee_id=req.employee_id AND request_key='employment-recovery:'||req.id::text;
    SELECT * INTO approval FROM payroll_psp_recovery_reviews WHERE company_id=co AND case_id=assessed.id;
    IF assessed.id IS NULL OR approval.id IS NULL OR approval.reviewed_by<>rev.reviewed_by
       OR approval.creation_xid<>rev.creation_xid OR (same_tx AND approval.creation_xid<>txid_current())
       OR assessed.payload->>'source_kind' IS DISTINCT FROM 'employment_expansion'
       OR (assessed.payload->>'employment_expansion_request_id')::integer IS DISTINCT FROM req.id
       OR assessed.principal_amount IS DISTINCT FROM pit_delta OR assessed.penalty_amount<>0
       OR NOT EXISTS(SELECT 1 FROM journal_entries WHERE company_id=co AND id=approval.recognition_journal_id
                     AND status='posted' AND entry_date=assessed.assessed_on AND reversal_of_id IS NULL) THEN
        PERFORM erp_pspr_fail('Employment underpayment needs the matching independent recovery and posted journal in one transaction');
    END IF;
    IF same_tx THEN PERFORM erp_pspr_case_check(assessed); END IF;
END$$;"""

_REVIEW_BEFORE = r"""CREATE OR REPLACE FUNCTION erp_employment_review_check(co integer, rid integer, complete boolean) RETURNS void LANGUAGE plpgsql AS $$
DECLARE req payroll_employment_expansion_requests%ROWTYPE; rev payroll_employment_expansion_reviews%ROWTYPE; app payroll_sick_correction_applications%ROWTYPE;
 p payroll_periods%ROWTYPE; c payroll_calculations%ROWTYPE; old payroll_calculations%ROWTYPE; inp payroll_inputs%ROWTYPE;
 r payroll_sick_payroll_revisions%ROWTYPE; j journal_entries%ROWTYPE; slice payroll_input_salary_slices%ROWTYPE;
 m jsonb; member jsonb; proof jsonb; before_money jsonb; after_money jsonb; actual_ids jsonb; n integer;
 before_lines jsonb; after_lines jsonb; old_ids jsonb; fresh_ids jsonb; expected_input jsonb; replay jsonb; expected_gross numeric;
BEGIN
 SELECT * INTO rev FROM payroll_employment_expansion_reviews WHERE company_id=co AND id=rid;
 SELECT * INTO req FROM payroll_employment_expansion_requests WHERE company_id=co AND id=rev.request_id;
 SELECT * INTO app FROM payroll_sick_correction_applications WHERE company_id=co AND id=rev.application_id;
 m:=rev.output_members;old_ids:=req.source_snapshot->'old_calculation_ids';fresh_ids:=req.source_snapshot->'fresh_contract_ids';
 IF rev.id IS NULL OR req.id IS NULL OR app.id IS NULL OR rev.reviewed_by=req.created_by
   OR rev.reviewed_fingerprint<>req.fingerprint OR rev.reviewed_source_sha256<>req.source_sha256
   OR req.fingerprint<>erp_psp_digest(req.payload) OR req.source_sha256<>erp_psp_digest(req.source_snapshot)
   OR app.source_kind<>'employment' OR app.created_by<>req.created_by OR app.request_fingerprint<>req.fingerprint
   OR app.request_key IS DISTINCT FROM 'employment:'||req.id::text OR app.reason<>req.payload->>'reason'
   OR app.correction_date<>(req.payload->>'correction_date')::date OR app.original_sick_id IS NOT NULL OR app.replacement_sick_id IS NOT NULL
   OR app.source_replacements::jsonb<>'{}'::jsonb OR m->>'schema' IS DISTINCT FROM 'payroll-employment-expansion-output-v1'
   OR (SELECT array_agg(k ORDER BY k) FROM jsonb_object_keys(m) k) IS DISTINCT FROM ARRAY['calculation_ids','fresh','replacements','schema']::text[]
   OR m->'calculation_ids' IS DISTINCT FROM app.payroll_calculation_ids::jsonb
   OR m->'calculation_ids' IS DISTINCT FROM (SELECT jsonb_agg(DISTINCT value::integer ORDER BY value::integer) FROM jsonb_array_elements_text(m->'calculation_ids'))
   OR old_ids IS DISTINCT FROM (SELECT jsonb_agg((v->>'original_calculation_id')::integer ORDER BY (v->>'original_calculation_id')::integer) FROM jsonb_array_elements(m->'replacements') v)
   OR fresh_ids IS DISTINCT FROM (SELECT jsonb_agg((v->>'employment_contract_id')::integer ORDER BY (v->>'employment_contract_id')::integer) FROM jsonb_array_elements(m->'fresh') v)
   OR m->'calculation_ids' IS DISTINCT FROM (SELECT jsonb_agg(cid ORDER BY cid) FROM (
     SELECT (v->>'replacement_calculation_id')::integer cid FROM jsonb_array_elements(m->'replacements') v
     UNION ALL SELECT (v->>'payroll_calculation_id')::integer FROM jsonb_array_elements(m->'fresh') v) members) THEN
   RAISE EXCEPTION 'Employment application requires exact independent review and complete partitioned outputs' USING ERRCODE='23514'; END IF;
 SELECT * INTO p FROM payroll_periods WHERE company_id=co AND id=req.payroll_period_id;
 SELECT jsonb_agg(x.id ORDER BY x.id) INTO actual_ids FROM payroll_calculations x JOIN employment_contracts ec ON ec.company_id=x.company_id AND ec.id=x.employment_contract_id
   WHERE x.company_id=co AND x.payroll_period_id=p.id AND ec.employee_id=req.employee_id AND ec.status<>'cancelled'
     AND ec.start_date<=p.end_date AND (ec.end_date IS NULL OR ec.end_date>=p.start_date)
     AND (x.revision=1 OR EXISTS(SELECT 1 FROM payroll_corrections pc WHERE pc.company_id=co AND pc.replacement_payroll_calculation_id=x.id))
     AND NOT EXISTS(SELECT 1 FROM payroll_corrections pc WHERE pc.company_id=co AND pc.original_payroll_calculation_id=x.id);
 IF actual_ids IS DISTINCT FROM m->'calculation_ids' THEN RAISE EXCEPTION 'Expansion outputs are not the complete current employee month' USING ERRCODE='23514'; END IF;
 IF complete THEN
   IF rev.creation_xid<>txid_current() THEN RAISE EXCEPTION 'Employment application must complete in its independent review transaction' USING ERRCODE='23514'; END IF;
   PERFORM erp_employment_source(req,false);
 END IF;
 FOR member IN SELECT value FROM jsonb_array_elements(m->'replacements') LOOP
   SELECT * INTO old FROM payroll_calculations WHERE company_id=co AND id=(member->>'original_calculation_id')::integer;
   SELECT * INTO c FROM payroll_calculations WHERE company_id=co AND id=(member->>'replacement_calculation_id')::integer;
   IF old.id IS NULL OR c.id IS NULL OR c.revision<>old.revision+1 OR c.calculated_by<>rev.reviewed_by
     OR (c.payroll_period_id,c.payroll_input_id,c.employment_contract_id,c.currency_code,c.gross_amount)
       IS DISTINCT FROM (old.payroll_period_id,old.payroll_input_id,old.employment_contract_id,old.currency_code,old.gross_amount)
     OR NOT EXISTS(SELECT 1 FROM payroll_corrections pc WHERE pc.company_id=co AND pc.original_payroll_calculation_id=old.id AND pc.replacement_payroll_calculation_id=c.id)
     OR (complete AND c.history_creation_xid::text IS DISTINCT FROM pg_current_xact_id()::text) THEN
     RAISE EXCEPTION 'Employment old member requires exact append-only successor with unchanged earnings' USING ERRCODE='23514'; END IF;
   SELECT jsonb_agg(to_jsonb(l)-ARRAY['id','payroll_calculation_id','created_at'] ORDER BY line_no) INTO before_lines FROM payroll_calculation_lines l WHERE company_id=co AND payroll_calculation_id=old.id;
   SELECT jsonb_agg(to_jsonb(l)-ARRAY['id','payroll_calculation_id','created_at'] ORDER BY line_no) INTO after_lines FROM payroll_calculation_lines l WHERE company_id=co AND payroll_calculation_id=c.id;
   IF before_lines IS DISTINCT FROM after_lines THEN RAISE EXCEPTION 'Expansion may not rewrite retained old earnings' USING ERRCODE='23514'; END IF;
   IF complete THEN
     SELECT * INTO r FROM payroll_sick_payroll_revisions WHERE company_id=co AND application_id=app.id AND original_calculation_id=old.id AND replacement_calculation_id=c.id;
     before_money:=erp_tax_policy_financial(old.id,co);after_money:=erp_tax_policy_financial(c.id,co);
     IF r.id IS NULL OR erp_tax_policy_money(r.original_financial::jsonb) IS DISTINCT FROM before_money
       OR erp_tax_policy_money(r.replacement_financial::jsonb) IS DISTINCT FROM after_money
       OR r.net_delta IS DISTINCT FROM (after_money->>'net')::numeric-(before_money->>'net')::numeric THEN
       RAISE EXCEPTION 'Employment financial revision differs from actual taxes and signed amounts' USING ERRCODE='23514'; END IF;
     IF (after_money->>'personal_income_tax')::numeric>(before_money->>'personal_income_tax')::numeric THEN
       RAISE EXCEPTION 'EMPLOYMENT_PIT_UNDERPAYMENT_REQUIRES_NATIVE_RECOVERY_ADAPTER' USING ERRCODE='23514'; END IF;
     IF before_money=after_money THEN
       IF r.journal_entry_id IS NOT NULL OR EXISTS(SELECT 1 FROM journal_entries WHERE company_id=co AND payroll_calculation_id=c.id) THEN
         RAISE EXCEPTION 'Zero employment correction must preserve exact money without fake journal' USING ERRCODE='23514'; END IF;
     ELSE
       PERFORM erp_tax_policy_journal_check(r.journal_entry_id,c.id,co,rev.reviewed_by,app.correction_date,before_money,after_money,false);
     END IF;
   END IF;
 END LOOP;
 FOR member IN SELECT value FROM jsonb_array_elements(m->'fresh') LOOP
   SELECT * INTO c FROM payroll_calculations WHERE company_id=co AND id=(member->>'payroll_calculation_id')::integer;
   SELECT * INTO inp FROM payroll_inputs WHERE company_id=co AND id=(member->>'payroll_input_id')::integer;
   SELECT value INTO proof FROM jsonb_array_elements(req.source_snapshot->'fresh_salary_sources') WHERE (value->>'employment_contract_id')::integer=(member->>'employment_contract_id')::integer;
   expected_input:=(to_jsonb(jsonb_populate_record(NULL::payroll_inputs,proof->'input_values'))-ARRAY['id','company_id','payroll_period_id','employment_contract_id','created_by','created_at','updated_at','history_sealed','history_epoch']);
   IF c.id IS NULL OR inp.id IS NULL OR proof IS NULL OR c.revision<>1 OR c.payroll_input_id<>inp.id
     OR c.payroll_period_id<>req.payroll_period_id OR inp.payroll_period_id<>req.payroll_period_id
     OR c.employment_contract_id<>(member->>'employment_contract_id')::integer OR inp.employment_contract_id<>c.employment_contract_id
     OR c.calculated_by<>rev.reviewed_by OR inp.created_by<>rev.reviewed_by
     OR (complete AND c.history_creation_xid::text IS DISTINCT FROM pg_current_xact_id()::text)
     OR EXISTS(SELECT 1 FROM payroll_corrections pc WHERE pc.company_id=co AND (pc.original_payroll_calculation_id=c.id OR pc.replacement_payroll_calculation_id=c.id))
     OR EXISTS(SELECT 1 FROM payroll_sick_payroll_revisions rr WHERE rr.company_id=co AND (rr.original_calculation_id=c.id OR rr.replacement_calculation_id=c.id))
     OR (to_jsonb(inp)-ARRAY['id','company_id','payroll_period_id','employment_contract_id','created_by','created_at','updated_at','history_sealed','history_epoch']) IS DISTINCT FROM expected_input
     OR c.minimum_wage_assessment::jsonb->'request' IS DISTINCT FROM proof->'minimum_wage_context' THEN
     RAISE EXCEPTION 'Fresh employee member must be a genuine first calculation from exact reviewed new input' USING ERRCODE='23514'; END IF;
   SELECT coalesce(jsonb_agg(to_jsonb(x)-ARRAY['id','company_id','payroll_input_id','created_at'] ORDER BY effective_from,effective_to,id),'[]') INTO after_lines FROM payroll_input_salary_slices x WHERE company_id=co AND payroll_input_id=inp.id;
   SELECT coalesce(jsonb_agg(to_jsonb(jsonb_populate_record(NULL::payroll_input_salary_slices,v))-ARRAY['id','company_id','payroll_input_id','created_at'] ORDER BY (v->>'effective_from')::date,(v->>'effective_to')::date),'[]') INTO before_lines FROM jsonb_array_elements(proof->'salary_slices') v;
   IF after_lines IS DISTINCT FROM before_lines THEN RAISE EXCEPTION 'Fresh input slices differ from independently reviewed native salary proof' USING ERRCODE='23514'; END IF;
   IF EXISTS(SELECT 1 FROM payroll_calculation_lines l WHERE l.company_id=co AND l.payroll_calculation_id=c.id AND l.line_type NOT IN ('salary','minimum_wage')) THEN
     RAISE EXCEPTION 'Fresh expansion needs dedicated integration for non-salary sources' USING ERRCODE='23514'; END IF;
   SELECT count(*) INTO n FROM payroll_input_salary_slices WHERE company_id=co AND payroll_input_id=inp.id;
   IF n<>(SELECT count(*) FROM payroll_calculation_lines WHERE company_id=co AND payroll_calculation_id=c.id AND line_type='salary') THEN
     RAISE EXCEPTION 'Fresh salary earning membership differs from reviewed slices' USING ERRCODE='23514'; END IF;
   FOR slice IN SELECT * FROM payroll_input_salary_slices WHERE company_id=co AND payroll_input_id=inp.id LOOP
     IF slice.worked_minutes>slice.scheduled_minutes OR NOT EXISTS(SELECT 1 FROM payroll_calculation_lines l WHERE l.company_id=co AND l.payroll_calculation_id=c.id AND l.line_type='salary'
       AND l.source_salary_rate_id=slice.salary_rate_id AND l.quantity=slice.effective_to-slice.effective_from+1 AND l.salary_rate_type='monthly' AND l.currency_code='UAH'
       AND l.source_effective_from=slice.effective_from AND l.source_effective_to=slice.effective_to
       AND l.rate=slice.salary_rate_amount AND l.amount=round(slice.salary_rate_amount*slice.worked_minutes/inp.monthly_norm_minutes,2)) THEN
       RAISE EXCEPTION 'Fresh salary must independently reconcile to native rate and verified worked time' USING ERRCODE='23514'; END IF;
   END LOOP;
   SELECT coalesce(sum(amount),0) INTO expected_gross FROM payroll_calculation_lines WHERE company_id=co AND payroll_calculation_id=c.id AND line_type='salary';
   expected_gross:=greatest(expected_gross,round(8647::numeric*inp.worked_minutes/(proof->'minimum_wage_context'->>'full_time_norm_minutes')::integer,2));
   IF c.gross_amount IS DISTINCT FROM expected_gross OR (c.minimum_wage_assessment::jsonb#>>'{correction_basis,payload,facts,ordinary_worked_minutes}')::integer IS DISTINCT FROM inp.worked_minutes
     OR EXISTS(SELECT 1 FROM payroll_calculation_lines l WHERE l.company_id=co AND l.payroll_calculation_id=c.id AND l.line_type='minimum_wage'
       AND (l.source_effective_from<>p.start_date OR l.source_effective_to<>p.end_date OR l.currency_code<>'UAH')) THEN
     RAISE EXCEPTION 'Fresh 2026 ordinary salary guarantee differs from actual verified norm and work' USING ERRCODE='23514'; END IF;
   replay:=erp_min_wage_replay(co,c.id,c.minimum_wage_assessment::jsonb->'request');
   SELECT coalesce(jsonb_agg(to_jsonb(l)-ARRAY['id','company_id','payroll_calculation_id','created_at'] ORDER BY l.line_no,l.id),'[]') INTO after_lines FROM payroll_calculation_lines l WHERE l.company_id=co AND l.payroll_calculation_id=c.id;
   IF c.gross_amount IS DISTINCT FROM (replay->>'gross_amount')::numeric OR after_lines IS DISTINCT FROM replay->'lines' THEN RAISE EXCEPTION 'Fresh minimum-wage guarantee differs from sealed native source' USING ERRCODE='23514'; END IF;
   IF complete THEN
     after_money:=erp_tax_policy_financial(c.id,co);
     SELECT * INTO j FROM journal_entries WHERE company_id=co AND payroll_calculation_id=c.id AND reversal_of_id IS NULL;
     PERFORM erp_tax_policy_journal_check(j.id,c.id,co,rev.reviewed_by,app.correction_date,'{}',after_money,true);
   END IF;
 END LOOP;
END$$;"""


# Only replace the prior unconditional PIT block. All old membership, native
# input, immutable history, monetary, journal and transaction checks remain.
_OLD = """     IF (after_money->>'personal_income_tax')::numeric>(before_money->>'personal_income_tax')::numeric THEN
       RAISE EXCEPTION 'EMPLOYMENT_PIT_UNDERPAYMENT_REQUIRES_NATIVE_RECOVERY_ADAPTER' USING ERRCODE='23514'; END IF;"""
_NEW = """     IF (after_money->>'personal_income_tax')::numeric>(before_money->>'personal_income_tax')::numeric
         AND NOT (req.payload ? 'recovery_basis') THEN
       RAISE EXCEPTION 'EMPLOYMENT_PIT_UNDERPAYMENT_REQUIRES_NATIVE_RECOVERY_ADAPTER' USING ERRCODE='23514'; END IF;"""
_COMPLETE = """   PERFORM erp_employment_source(req,false);"""
_LINKED = _COMPLETE + """
   IF req.payload ? 'recovery_basis' THEN
       PERFORM erp_employment_recovery_link(co,rev.id,true);
   END IF;"""
if _REVIEW_BEFORE.count(_OLD) != 1 or _REVIEW_BEFORE.count(_COMPLETE) != 1:
    raise RuntimeError('Unexpected original employment completion guard')
_REVIEW_AFTER = _REVIEW_BEFORE.replace(_OLD, _NEW).replace(_COMPLETE, _LINKED)

_WRAPPERS = (
    ('erp_employment_source', '(payroll_employment_expansion_requests,boolean)', _SOURCE),
    ('erp_pspr_case_check', '(payroll_psp_recovery_cases)', _CASE),
    ('erp_pspr_settlement_context', '(integer,integer,date,integer)', _SETTLEMENT),
)


def upgrade():
    op.execute(_BASIS)
    for name, signature, statement in _WRAPPERS:
        op.execute(f'ALTER FUNCTION {name}{signature} RENAME TO {name}_v1')
        op.execute(statement)
    op.execute(_LINK)
    op.execute(_REVIEW_AFTER)


def downgrade():
    op.execute('LOCK TABLE payroll_employment_expansion_requests, payroll_psp_recovery_cases IN ACCESS EXCLUSIVE MODE')
    op.execute("""DO $$ BEGIN
      IF EXISTS(SELECT 1 FROM payroll_employment_expansion_requests WHERE payload ? 'recovery_basis')
          OR EXISTS(SELECT 1 FROM payroll_psp_recovery_cases WHERE payload->>'source_kind'='employment_expansion') THEN
        RAISE EXCEPTION 'Retained employment recovery history prevents downgrade' USING ERRCODE='23514';
      END IF;
    END $$;""")
    op.execute(_REVIEW_BEFORE)
    op.execute('DROP FUNCTION erp_employment_recovery_link(integer,integer,boolean)')
    for name, signature, _ in reversed(_WRAPPERS):
        op.execute(f'DROP FUNCTION {name}{signature}')
        op.execute(f'ALTER FUNCTION {name}_v1{signature} RENAME TO {name}')
    op.execute('DROP FUNCTION erp_employment_recovery_basis(payroll_employment_expansion_requests)')

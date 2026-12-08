"""Native employer episodes for PSP; old source contexts remain retained."""
from alembic import op
revision = 'p13pspepi261208'
down_revision = 'p13incomecls261208'
branch_labels = None
depends_on = None

_PREVIOUS_FUNCTIONS = (
    r"""CREATE OR REPLACE FUNCTION erp_psp_claim_context(co integer, emp integer, month_day date) RETURNS jsonb LANGUAGE plpgsql AS $$
DECLARE c payroll_psp_claims%ROWTYPE; r payroll_psp_claim_reviews%ROWTYPE; previous payroll_psp_claims%ROWTYPE;
  app_doc payroll_psp_documents%ROWTYPE; manifest jsonb; reference jsonb; lineage jsonb:='[]'; events jsonb:='{}';
  withdrawals jsonb:='{}'; withdrawal_day date;
  doc_events jsonb:='{}'; child_identities jsonb:='{}'; contributing integer[]:='{}'; base_id integer; anchor_id integer;
  event jsonb; item jsonb; key text; doc_key text; doc_id text; child_key text; end_day date:=(month_day+interval '1 month - 1 day')::date;
BEGIN
  IF extract(day FROM month_day)<>1 THEN RAISE EXCEPTION 'PSP context month must begin on day one' USING ERRCODE='23514'; END IF;
  FOR c IN SELECT p.* FROM payroll_psp_claims p JOIN payroll_psp_claim_reviews v ON v.company_id=p.company_id AND v.claim_id=p.id AND v.decision='approved'
    WHERE p.company_id=co AND p.employee_id=emp AND p.event_kind='withdrawal' ORDER BY p.revision LOOP
    withdrawals:=withdrawals||jsonb_build_object(c.payload#>>'{data,facts,application_document_id}',erp_psp_withdrawal_month(c));
  END LOOP;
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
    withdrawal_day:=(withdrawals->>app_doc.id::text)::date;
    IF withdrawals<>'{}'::jsonb THEN reference:=reference||jsonb_build_object('withdrawal_effective_month',withdrawal_day); END IF;
    lineage:=lineage||jsonb_build_array(reference);
    IF app_doc.received_on<=end_day AND c.event_kind IN ('application','change','status_event','violation_notice','withdrawal')
      AND (withdrawal_day IS NULL OR withdrawal_day<=month_day) THEN base_id:=c.id; END IF;
    IF c.event_kind='restoration_evidence' AND c.received_on<=end_day THEN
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
    IF c.supersedes_id IS DISTINCT FROM anchor_id THEN CONTINUE; END IF;
    PERFORM erp_psp_claim_manifest(c); PERFORM erp_psp_facts_check(c);
    withdrawal_day:=CASE WHEN c.event_kind='withdrawal' THEN erp_psp_withdrawal_month(c,false) END;
    SELECT * INTO app_doc FROM payroll_psp_documents WHERE company_id=co AND id=(c.payload#>>'{data,facts,application_document_id}')::integer;
    IF (c.event_kind IN ('application','change') AND app_doc.received_on<=end_day)
      OR (c.event_kind IN ('status_event','violation_notice','restoration_evidence') AND c.received_on<=end_day)
      OR (c.event_kind='withdrawal' AND c.received_on<=end_day AND (withdrawal_day IS NULL OR withdrawal_day<=month_day))
      OR EXISTS (SELECT 1 FROM jsonb_array_elements(c.payload#>'{data,facts,events}') e WHERE erp_psp_event_effective(e)<=month_day
        AND NOT events ? erp_psp_digest(jsonb_build_object('kind',e->'kind','occurred_on',e->'occurred_on','subject_key',e->'subject_key','category',e->'category'))) THEN
      RAISE EXCEPTION 'Pending PSP facts require independent review for this income month' USING ERRCODE='23514'; END IF;
  END LOOP;
  IF base_id IS NOT NULL THEN contributing:=array_append(contributing,base_id); END IF;
  RETURN jsonb_build_object('schema',CASE WHEN withdrawals='{}'::jsonb THEN 'psp-approved-claim-context-v1' ELSE 'psp-approved-claim-context-v2' END,'company_id',co,'employee_id',emp,'income_month',month_day,
    'anchor_id',anchor_id,'entitlement_claim_id',base_id,'approved_lineage',lineage,
    'contributing_claims',(SELECT coalesce(jsonb_agg(value ORDER BY ord),'[]') FROM jsonb_array_elements(lineage) WITH ORDINALITY t(value,ord) WHERE (value->>'claim_id')::integer=ANY(contributing)),
    'lifecycle_events',(SELECT coalesce(jsonb_agg(kv.value ORDER BY kv.key COLLATE "C"),'[]') FROM jsonb_each(events) kv));
END $$;""",
    r"""CREATE OR REPLACE FUNCTION erp_psp_context_facts(context jsonb) RETURNS jsonb LANGUAGE plpgsql AS $$
DECLARE facts jsonb;
BEGIN
  IF context->>'entitlement_claim_id' IS NULL THEN RETURN NULL; END IF;
  SELECT payload#>'{data,facts}' INTO facts FROM payroll_psp_claims WHERE company_id=(context->>'company_id')::integer AND id=(context->>'entitlement_claim_id')::integer;
  RETURN jsonb_set(facts,ARRAY['events'],(SELECT coalesce(jsonb_agg(value-ARRAY['source_claim_id','source_review_id','source_claim_fingerprint','document_manifest_sha256','event_sha256'] ORDER BY ord),'[]')
    FROM jsonb_array_elements(context->'lifecycle_events') WITH ORDINALITY t(value,ord)));
END $$;""",
    r"""CREATE OR REPLACE FUNCTION erp_psp_entitlement(co integer, emp integer, facts jsonb, month_day date, wage numeric, income_ids jsonb)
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
END $$;""",
)

_FUNCTIONS = (
    r"""CREATE FUNCTION erp_psp_employment_context(co integer, emp integer, month_day date, context jsonb)
RETURNS jsonb LANGUAGE plpgsql AS $$
DECLARE c employment_contracts%ROWTYPE; item jsonb; last_episode jsonb; episodes jsonb:='[]'; contracts jsonb:='[]';
  selected jsonb; ending date:=(month_day+interval '1 month - 1 day')::date; event jsonb; reference jsonb;
  data jsonb; previous_facts jsonb; selected_facts jsonb; app_id integer; received date; prior_id integer;
  previous_end date; reason text; same_month text; superseded jsonb; body jsonb; ordinal integer;
BEGIN
  IF extract(day FROM month_day)<>1 OR context->>'company_id' IS DISTINCT FROM co::text
    OR context->>'employee_id' IS DISTINCT FROM emp::text OR (context->>'income_month')::date IS DISTINCT FROM month_day THEN
    RAISE EXCEPTION 'PSP employment context scope mismatch' USING ERRCODE='23514'; END IF;
  FOR c IN SELECT ec.* FROM employment_contracts ec WHERE ec.company_id=co AND ec.employee_id=emp
    AND ec.status<>'cancelled' AND ec.start_date<=ending ORDER BY ec.start_date,ec.id LOOP
    IF c.employment_kind IS NULL OR c.employment_kind NOT IN ('primary','internal_secondary','external_secondary')
      OR c.status NOT IN ('active','ended') OR (c.end_date IS NOT NULL AND c.end_date<c.start_date)
      OR (c.status='active') IS DISTINCT FROM (c.end_date IS NULL) THEN
      RAISE EXCEPTION 'Invalid native employment episode' USING ERRCODE='23514'; END IF;
    contracts:=contracts||jsonb_build_array(jsonb_build_object('id',c.id,'company_id',co,'employee_id',emp,
      'start_date',c.start_date,'end_date',c.end_date,'status',c.status,'employment_kind',c.employment_kind));
    ordinal:=jsonb_array_length(episodes)-1;
    last_episode:=episodes->ordinal;
    IF ordinal<0 OR ((last_episode->>'end_date') IS NOT NULL AND c.start_date>(last_episode->>'end_date')::date) THEN
      episodes:=episodes||jsonb_build_array(jsonb_build_object('start_date',c.start_date,'end_date',c.end_date,'contract_ids',jsonb_build_array(c.id)));
    ELSE
      last_episode:=jsonb_set(last_episode,ARRAY['contract_ids'],(last_episode->'contract_ids')||jsonb_build_array(c.id));
      last_episode:=jsonb_set(last_episode,ARRAY['end_date'],coalesce(to_jsonb(CASE
        WHEN last_episode->>'end_date' IS NULL OR c.end_date IS NULL THEN NULL::date
        ELSE greatest((last_episode->>'end_date')::date,c.end_date) END),'null'::jsonb));
      episodes:=jsonb_set(episodes,ARRAY[ordinal::text],last_episode);
    END IF;
  END LOOP;
  SELECT coalesce(jsonb_agg(value ORDER BY (value->>'id')::integer),'[]') INTO contracts FROM jsonb_array_elements(contracts);
  FOR ordinal IN 0..jsonb_array_length(episodes)-1 LOOP
    last_episode:=episodes->ordinal;
    SELECT jsonb_agg(value ORDER BY value::integer) INTO item FROM jsonb_array_elements(last_episode->'contract_ids');
    episodes:=jsonb_set(episodes,ARRAY[ordinal::text,'contract_ids'],item);
  END LOOP;
  FOR event IN SELECT value FROM jsonb_array_elements(context->'lifecycle_events') WHERE value->>'kind'='employment_termination' LOOP
    IF event->>'subject_key' IS DISTINCT FROM 'employee' OR event->>'category' IS NOT NULL
      OR NOT EXISTS(SELECT 1 FROM jsonb_array_elements(episodes) ep WHERE ep->>'end_date'=event->>'occurred_on') THEN
      RAISE EXCEPTION 'Employer termination contradicts native contracts' USING ERRCODE='23514'; END IF;
  END LOOP;
  IF jsonb_array_length(episodes)<=1 AND NOT EXISTS(SELECT 1 FROM jsonb_array_elements(context->'lifecycle_events') e
    WHERE e->>'kind'='employment_termination') THEN RETURN NULL; END IF;
  selected:=episodes->(jsonb_array_length(episodes)-1);
  SELECT p.payload->'data' INTO data FROM payroll_psp_claims p WHERE p.company_id=co AND p.employee_id=emp
    AND p.id=(context->>'entitlement_claim_id')::integer;
  app_id:=(data#>>'{facts,application_document_id}')::integer;
  SELECT value INTO reference FROM jsonb_array_elements(context->'approved_lineage')
    WHERE (value->>'claim_id')::integer=(context->>'entitlement_claim_id')::integer;
  received:=(reference->>'application_received_on')::date;
  IF selected IS NULL OR ((selected->>'end_date') IS NOT NULL AND (selected->>'end_date')::date<month_day) THEN
    reason:='AFTER_LAST_ELIGIBLE_EMPLOYEE_MONTH';
  ELSIF jsonb_array_length(episodes)>1 THEN
    IF received IS NULL OR received<(selected->>'start_date')::date THEN
      reason:='REEMPLOYMENT_REQUIRES_NEW_APPROVED_APPLICATION';
    ELSIF date_trunc('month',(selected->>'start_date')::date)=month_day THEN
      previous_end:=(episodes->(jsonb_array_length(episodes)-2)->>'end_date')::date;
      IF date_trunc('month',previous_end)=month_day THEN
        SELECT (value->>'claim_id')::integer INTO prior_id FROM jsonb_array_elements(context->'approved_lineage')
          WITH ORDINALITY AS x(value,ord) WHERE (value->>'application_received_on')::date<=previous_end ORDER BY ord DESC LIMIT 1;
        IF prior_id IS NOT NULL THEN
          SELECT p.payload#>'{data,facts}' INTO previous_facts FROM payroll_psp_claims p WHERE p.company_id=co AND p.employee_id=emp AND p.id=prior_id;
          selected_facts:=data->'facts';
          IF previous_facts->'application_document_id'=selected_facts->'application_document_id' THEN
            RAISE EXCEPTION 'Same month reemployment requires distinct new application' USING ERRCODE='23514'; END IF;
          previous_facts:=previous_facts-ARRAY['events','application_document_id'];
          selected_facts:=selected_facts-ARRAY['events','application_document_id'];
          previous_facts:=jsonb_set(previous_facts,ARRAY['grounds'],(SELECT jsonb_agg(value ORDER BY value->>'category') FROM jsonb_array_elements(previous_facts->'grounds')));
          selected_facts:=jsonb_set(selected_facts,ARRAY['grounds'],(SELECT jsonb_agg(value ORDER BY value->>'category') FROM jsonb_array_elements(selected_facts->'grounds')));
          previous_facts:=jsonb_set(previous_facts,ARRAY['children'],(SELECT coalesce(jsonb_agg(value ORDER BY value->>'key'),'[]') FROM jsonb_array_elements(previous_facts->'children')));
          selected_facts:=jsonb_set(selected_facts,ARRAY['children'],(SELECT coalesce(jsonb_agg(value ORDER BY value->>'key'),'[]') FROM jsonb_array_elements(selected_facts->'children')));
          IF previous_facts IS DISTINCT FROM selected_facts THEN
            RAISE EXCEPTION 'Same month reemployment changed entitlement requires reviewed selector' USING ERRCODE='23514'; END IF;
        END IF;
        same_month:='UNCHANGED_ENTITLEMENT_SINGLE_EMPLOYEE_MONTH';
      END IF;
    END IF;
  END IF;
  SELECT coalesce(jsonb_agg(DISTINCT value->>'occurred_on' ORDER BY value->>'occurred_on'),'[]') INTO superseded
    FROM jsonb_array_elements(context->'lifecycle_events') WHERE value->>'kind'='employment_termination'
    AND reason IS NULL AND selected IS NOT NULL AND value->>'occurred_on'<selected->>'start_date';
  body:=jsonb_build_object('schema','psp-employment-episodes-v1','company_id',co,'employee_id',emp,'income_month',month_day,
    'contracts',contracts,'episodes',episodes,'selected_episode_start',selected->'start_date',
    'selected_application_document_id',app_id,'selected_application_received_on',received,
    'previous_application_claim_id',prior_id,'same_month_scope',same_month,
    'superseded_termination_dates',superseded,'not_applied_reason',reason);
  RETURN body||jsonb_build_object('source_sha256',erp_psp_digest(body));
END $$;
""",
    r"""CREATE OR REPLACE FUNCTION erp_psp_claim_context(co integer, emp integer, month_day date) RETURNS jsonb LANGUAGE plpgsql AS $$
DECLARE c payroll_psp_claims%ROWTYPE; r payroll_psp_claim_reviews%ROWTYPE; previous payroll_psp_claims%ROWTYPE;
  employment jsonb; context jsonb; app_doc payroll_psp_documents%ROWTYPE; manifest jsonb; reference jsonb; lineage jsonb:='[]'; events jsonb:='{}';
  withdrawals jsonb:='{}'; withdrawal_day date;
  doc_events jsonb:='{}'; child_identities jsonb:='{}'; contributing integer[]:='{}'; base_id integer; anchor_id integer;
  event jsonb; item jsonb; key text; doc_key text; doc_id text; child_key text; end_day date:=(month_day+interval '1 month - 1 day')::date;
BEGIN
  IF extract(day FROM month_day)<>1 THEN RAISE EXCEPTION 'PSP context month must begin on day one' USING ERRCODE='23514'; END IF;
  FOR c IN SELECT p.* FROM payroll_psp_claims p JOIN payroll_psp_claim_reviews v ON v.company_id=p.company_id AND v.claim_id=p.id AND v.decision='approved'
    WHERE p.company_id=co AND p.employee_id=emp AND p.event_kind='withdrawal' ORDER BY p.revision LOOP
    withdrawals:=withdrawals||jsonb_build_object(c.payload#>>'{data,facts,application_document_id}',erp_psp_withdrawal_month(c));
  END LOOP;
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
    withdrawal_day:=(withdrawals->>app_doc.id::text)::date;
    IF withdrawals<>'{}'::jsonb THEN reference:=reference||jsonb_build_object('withdrawal_effective_month',withdrawal_day); END IF;
    lineage:=lineage||jsonb_build_array(reference);
    IF app_doc.received_on<=end_day AND c.event_kind IN ('application','change','status_event','violation_notice','withdrawal')
      AND (withdrawal_day IS NULL OR withdrawal_day<=month_day) THEN base_id:=c.id; END IF;
    IF c.event_kind='restoration_evidence' AND c.received_on<=end_day THEN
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
    IF c.supersedes_id IS DISTINCT FROM anchor_id THEN CONTINUE; END IF;
    PERFORM erp_psp_claim_manifest(c); PERFORM erp_psp_facts_check(c);
    withdrawal_day:=CASE WHEN c.event_kind='withdrawal' THEN erp_psp_withdrawal_month(c,false) END;
    SELECT * INTO app_doc FROM payroll_psp_documents WHERE company_id=co AND id=(c.payload#>>'{data,facts,application_document_id}')::integer;
    IF (c.event_kind IN ('application','change') AND app_doc.received_on<=end_day)
      OR (c.event_kind IN ('status_event','violation_notice','restoration_evidence') AND c.received_on<=end_day)
      OR (c.event_kind='withdrawal' AND c.received_on<=end_day AND (withdrawal_day IS NULL OR withdrawal_day<=month_day))
      OR EXISTS (SELECT 1 FROM jsonb_array_elements(c.payload#>'{data,facts,events}') e WHERE erp_psp_event_effective(e)<=month_day
        AND NOT events ? erp_psp_digest(jsonb_build_object('kind',e->'kind','occurred_on',e->'occurred_on','subject_key',e->'subject_key','category',e->'category'))) THEN
      RAISE EXCEPTION 'Pending PSP facts require independent review for this income month' USING ERRCODE='23514'; END IF;
  END LOOP;
  IF base_id IS NOT NULL THEN contributing:=array_append(contributing,base_id); END IF;
  context:=jsonb_build_object('schema',CASE WHEN withdrawals='{}'::jsonb THEN 'psp-approved-claim-context-v1' ELSE 'psp-approved-claim-context-v2' END,'company_id',co,'employee_id',emp,'income_month',month_day,
    'anchor_id',anchor_id,'entitlement_claim_id',base_id,'approved_lineage',lineage,
    'contributing_claims',(SELECT coalesce(jsonb_agg(value ORDER BY ord),'[]') FROM jsonb_array_elements(lineage) WITH ORDINALITY t(value,ord) WHERE (value->>'claim_id')::integer=ANY(contributing)),
    'lifecycle_events',(SELECT coalesce(jsonb_agg(kv.value ORDER BY kv.key COLLATE "C"),'[]') FROM jsonb_each(events) kv));
  employment:=erp_psp_employment_context(co,emp,month_day,context);
  IF employment IS NOT NULL THEN context:=context||jsonb_build_object('schema','psp-approved-claim-context-v3','employment_episode',employment); END IF;
  RETURN context;
END $$;""",
    r"""CREATE OR REPLACE FUNCTION erp_psp_context_facts(context jsonb) RETURNS jsonb LANGUAGE plpgsql AS $$
DECLARE facts jsonb;
BEGIN
  IF context->>'entitlement_claim_id' IS NULL THEN RETURN NULL; END IF;
  SELECT payload#>'{data,facts}' INTO facts FROM payroll_psp_claims WHERE company_id=(context->>'company_id')::integer AND id=(context->>'entitlement_claim_id')::integer;
  facts:=jsonb_set(facts,ARRAY['events'],(SELECT coalesce(jsonb_agg(value-ARRAY['source_claim_id','source_review_id','source_claim_fingerprint','document_manifest_sha256','event_sha256'] ORDER BY ord),'[]')
    FROM jsonb_array_elements(context->'lifecycle_events') WITH ORDINALITY t(value,ord)));
  IF context ? 'employment_episode' THEN facts:=facts||jsonb_build_object('_employment_episode',context->'employment_episode'); END IF;
  RETURN facts;
END $$;""",
    r"""CREATE OR REPLACE FUNCTION erp_psp_entitlement(co integer, emp integer, facts jsonb, month_day date, wage numeric, income_ids jsonb)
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
    reason:=facts#>>'{_employment_episode,not_applied_reason}';
    IF reason IS NOT NULL AND reason NOT IN ('AFTER_LAST_ELIGIBLE_EMPLOYEE_MONTH','REEMPLOYMENT_REQUIRES_NEW_APPROVED_APPLICATION') THEN
      RAISE EXCEPTION 'Invalid native employment outcome' USING ERRCODE='23514'; END IF;
    IF reason IS NULL THEN
    FOR event IN SELECT value FROM jsonb_array_elements(facts->'events') LOOP
      IF event->>'kind' IN ('employment_termination','employee_death','residency_lost') AND date_trunc('month',(event->>'occurred_on')::date)<month_day
        AND NOT (event->>'kind'='employment_termination' AND coalesce(
          (facts#>'{_employment_episode,superseded_termination_dates}') @> jsonb_build_array(event->'occurred_on'),false)) THEN
        reason:='AFTER_LAST_ELIGIBLE_EMPLOYEE_MONTH'; EXIT; END IF;
      IF event->>'kind'='verified_169_2_4_violation' AND date_trunc('month',(event->>'occurred_on')::date)<=month_day THEN
        reason:='RIGHT_SUSPENDED_BY_169_2_4'; EXIT; END IF;
    END LOOP;
    END IF;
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
END $$;""",
)

def upgrade():
    for statement in _FUNCTIONS:
        op.execute(statement)


def downgrade():
    op.execute("""DO $$ BEGIN
      IF EXISTS(SELECT 1 FROM payroll_psp_monthly_decisions WHERE source_snapshot#>'{claim,employment_episode}' IS NOT NULL)
        OR EXISTS(SELECT 1 FROM payroll_tax_policy_correction_requests WHERE source_snapshot#>'{psp_claim_context,employment_episode}' IS NOT NULL)
        OR EXISTS(SELECT 1 FROM payroll_minimum_wage_correction_requests WHERE source_snapshot#>'{psp_claim_context,employment_episode}' IS NOT NULL) THEN
        RAISE EXCEPTION 'Retained employment episode history prevents downgrade' USING ERRCODE='23514';
      END IF;
    END $$""")
    for statement in _PREVIOUS_FUNCTIONS:
        op.execute(statement)
    op.execute('DROP FUNCTION erp_psp_employment_context(integer,integer,date,jsonb)')

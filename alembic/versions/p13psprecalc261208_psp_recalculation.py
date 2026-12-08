"""Reviewed PSP lifecycle and complete mandatory recalculation batches.

No existing JSON or financial history is rewritten. Ordinary request payloads
and v1 contexts without withdrawal keep their exact previous representation.
"""
from alembic import op
import sqlalchemy as sa

revision = 'p13psprecalc261208'
down_revision = 'p13psp261208'
branch_labels = None
depends_on = None

_SOURCE_PREIMAGE_SHA256 = '0bf81e99d968e7afa7633a6d537e2111af41dfe36fb68d59cfa1eb501377f6f9'

_PREVIOUS_FUNCTIONS = (
    r"""CREATE OR REPLACE FUNCTION erp_psp_ground(co integer, emp integer, facts jsonb, ground jsonb, month_day date, wage numeric)
RETURNS jsonb LANGUAGE plpgsql AS $$
DECLARE category text:=ground->>'category'; end_day date:=(month_day+interval '1 month - 1 day')::date;
  event jsonb; child jsonb; requirements jsonb; doc_ids jsonb; all_docs jsonb:='[]'; keys jsonb:='[]';
  child_key text; child_count integer:=0; wanted jsonb:=ground->'child_keys'; relation text; status text:=ground->>'status';
  loss_month boolean:=false; birthday16 date; birthday18 date; factor numeric; lim numeric:=4660; required_status text[];
BEGIN
  IF category NOT IN ('base','children_two_plus','single_parent_child','disabled_child','chornobyl_1_2','student_no_budget_stipend',
    'disability_i_ii','lifelong_human_rights_scholar','combat_abroad','highest_awards','wwii_or_disabled_combat_abroad',
    'nazi_persecution_or_rehabilitated','forced_removal','leningrad_blockade') OR category IS NULL THEN
    RAISE EXCEPTION 'Unknown PSP category' USING ERRCODE='23514';
  END IF;
  IF (ground->>'began_on')::date>end_day THEN RETURN erp_psp_candidate(category,wage,reason=>'STATUS_NOT_STARTED'); END IF;
  FOR event IN SELECT value FROM jsonb_array_elements(facts->'events') WHERE value->>'kind'='status_lost' AND value->>'category'=category LOOP
    IF category IN ('base','children_two_plus','single_parent_child','disabled_child') THEN
      RAISE EXCEPTION 'Unclassified PSP status-loss rule' USING ERRCODE='23514';
    END IF;
    IF date_trunc('month',(event->>'occurred_on')::date)<month_day THEN
      RETURN erp_psp_candidate(category,wage,reason=>'STATUS_LOST_PREVIOUS_MONTH');
    END IF;
    loss_month:=loss_month OR date_trunc('month',(event->>'occurred_on')::date)=month_day;
  END LOOP;
  IF category='base' THEN RETURN erp_psp_candidate(category,wage,1664); END IF;
  IF category IN ('children_two_plus','single_parent_child','disabled_child') THEN
    IF wanted='[]'::jsonb THEN SELECT coalesce(jsonb_agg(value->>'key' ORDER BY ord),'[]') INTO wanted
      FROM jsonb_array_elements(facts->'children') WITH ORDINALITY t(value,ord); END IF;
    IF jsonb_array_length(wanted)<>(SELECT count(DISTINCT value) FROM jsonb_array_elements_text(wanted))
      OR EXISTS (SELECT 1 FROM jsonb_array_elements_text(wanted) k WHERE NOT EXISTS (
        SELECT 1 FROM jsonb_array_elements(facts->'children') c WHERE c->>'key'=k)) THEN
      RAISE EXCEPTION 'Invalid PSP child membership' USING ERRCODE='23514';
    END IF;
    FOR child IN SELECT value FROM jsonb_array_elements(facts->'children') WHERE wanted @> jsonb_build_array(value->>'key') LOOP
      child_key:=child->>'key'; relation:=child->>'relationship';
      IF relation IS NULL OR relation NOT IN ('parent','guardian','trustee') THEN RAISE EXCEPTION 'Unclassified child relationship' USING ERRCODE='23514'; END IF;
      IF NOT (child->>'was_maintained_in_eligible_period')::boolean OR (child->>'born_on')::date>end_day
        OR extract(year FROM (child->>'born_on')::date)+18<extract(year FROM month_day)
        OR (category='disabled_child' AND NOT (child->>'disabled_during_eligible_period')::boolean) THEN CONTINUE; END IF;
      IF EXISTS (SELECT 1 FROM jsonb_array_elements(facts->'events') e WHERE e->>'subject_key'=child_key
        AND date_trunc('month',(e->>'occurred_on')::date)<=month_day
        AND ((e->>'kind'='child_death' AND extract(year FROM (e->>'occurred_on')::date)<extract(year FROM month_day))
          OR e->>'kind' IN ('parent_rights_lost','child_state_maintenance','child_cadet_state_maintenance'))) THEN CONTINUE; END IF;
      IF category='disabled_child' AND EXISTS (SELECT 1 FROM jsonb_array_elements(facts->'events') e
        WHERE e->>'subject_key'=child_key AND e->>'kind'='child_disability_ended' AND date_trunc('month',(e->>'occurred_on')::date)<=month_day) THEN
        RAISE EXCEPTION 'Unclassified child disability end month' USING ERRCODE='23514';
      END IF;
      requirements:='[["birth_or_parentage_or_foreign_age"]]';
      IF relation IN ('guardian','trustee') THEN requirements:=requirements||'[["guardianship_order"]]'::jsonb; END IF;
      IF category='disabled_child' THEN
        birthday16:=((child->>'born_on')::date+interval '16 years')::date;
        IF date_trunc('month',birthday16)=month_day AND extract(day FROM birthday16)<>1 THEN
          RAISE EXCEPTION 'Unverified midmonth child medical transition' USING ERRCODE='23514';
        END IF;
        requirements:=requirements||CASE WHEN end_day<birthday16 THEN '[["child_under16_moh_conclusion"]]'::jsonb
          ELSE '[["child_pension_certificate","child16_18_msec"]]'::jsonb END;
      END IF;
      birthday18:=((child->>'born_on')::date+interval '18 years')::date;
      doc_ids:=erp_psp_document_set(co,emp,child->'document_ids',child_key,end_day,requirements,false,birthday18);
      IF doc_ids IS NULL THEN CONTINUE; END IF;
      keys:=keys||jsonb_build_array(child_key); all_docs:=all_docs||doc_ids; child_count:=child_count+1;
    END LOOP;
    IF category='children_two_plus' AND child_count<2 THEN RETURN erp_psp_candidate(category,wage,reason=>'FEWER_THAN_TWO_ELIGIBLE_CHILDREN'); END IF;
    IF child_count=0 THEN RETURN erp_psp_candidate(category,wage,reason=>'NO_ELIGIBLE_CHILDREN'); END IF;
    IF category='single_parent_child' THEN
      IF status IS NULL OR status NOT IN ('single_mother','single_father','widow','widower','guardian','trustee') THEN
        RETURN erp_psp_candidate(category,wage,reason=>'SINGLE_PARENT_STATUS_NOT_CONFIRMED'); END IF;
      IF ground->>'not_in_registered_marriage' IS NULL THEN RAISE EXCEPTION 'Marital status fact required' USING ERRCODE='23514'; END IF;
      IF NOT (ground->>'not_in_registered_marriage')::boolean THEN
        IF status IN ('widow','widower') THEN RAISE EXCEPTION 'Unclassified remarriage cessation month' USING ERRCODE='23514'; END IF;
        RETURN erp_psp_candidate(category,wage,reason=>'REGISTERED_MARRIAGE_EXCLUDES_SINGLE_PARENT_STATUS');
      END IF;
      IF EXISTS (SELECT 1 FROM jsonb_array_elements(facts->'children') c WHERE keys @> jsonb_build_array(c->>'key')
        AND c->>'relationship' IS DISTINCT FROM CASE WHEN status IN ('guardian','trustee') THEN status ELSE 'parent' END)
        OR EXISTS (SELECT 1 FROM jsonb_array_elements(facts->'events') e WHERE e->>'kind'='remarriage' AND date_trunc('month',(e->>'occurred_on')::date)<=month_day) THEN
        RAISE EXCEPTION 'Single-parent relationship or remarriage requires factual resolution' USING ERRCODE='23514';
      END IF;
      requirements:='[["passport"]]';
      IF status IN ('widow','widower') THEN requirements:=requirements||'[["marriage_certificate"],["spouse_death_certificate"]]'::jsonb; END IF;
      doc_ids:=erp_psp_document_set(co,emp,ground->'document_ids','employee',end_day,requirements);
      IF doc_ids IS NULL THEN RETURN erp_psp_candidate(category,wage,reason=>'REQUIRED_DOCUMENTS_NOT_RECEIVED'); END IF;
      all_docs:=all_docs||doc_ids;
    END IF;
    IF (facts->>'threshold_multiplier_elected')::boolean THEN lim:=4660*child_count; END IF;
    factor:=CASE WHEN category='children_two_plus' THEN 1 ELSE 1.5 END;
    RETURN erp_psp_candidate(category,wage,1664*factor*child_count,lim,'ELIGIBLE',
      (SELECT jsonb_agg(value ORDER BY value) FROM jsonb_array_elements(keys)),
      (SELECT coalesce(jsonb_agg(DISTINCT value ORDER BY value),'[]') FROM jsonb_array_elements(all_docs)));
  END IF;
  required_status:=CASE category
    WHEN 'chornobyl_1_2' THEN ARRAY['category_1','category_2','qualified_presidium_award']
    WHEN 'student_no_budget_stipend' THEN ARRAY['student_no_budget_scholarship']
    WHEN 'disability_i_ii' THEN ARRAY['group_i','group_ii']
    WHEN 'lifelong_human_rights_scholar' THEN ARRAY['presidential_lifelong_human_rights_scholarship']
    WHEN 'combat_abroad' THEN ARRAY['combat_abroad_after_wwii_law3551']
    WHEN 'highest_awards' THEN ARRAY['hero_ukraine','hero_ussr','hero_socialist_labour','full_glory_order','full_labour_glory_order','four_or_more_courage_medals']
    WHEN 'wwii_or_disabled_combat_abroad' THEN ARRAY['wwii_combat','wwii_rear','combat_abroad_after_wwii_disability_i','combat_abroad_after_wwii_disability_ii']
    WHEN 'nazi_persecution_or_rehabilitated' THEN ARRAY['concentration_camp_or_ghetto','wartime_forced_detention','repressed','rehabilitated']
    WHEN 'forced_removal' THEN ARRAY['wwii_ussr_forced_removal_qualified_destination']
    WHEN 'leningrad_blockade' THEN ARRAY['leningrad_19410908_19440127'] END;
  IF status IS NULL OR NOT status=ANY(required_status) THEN RETURN erp_psp_candidate(category,wage,reason=>'CATEGORY_STATUS_NOT_CONFIRMED'); END IF;
  requirements:=CASE category
    WHEN 'chornobyl_1_2' THEN '[["chornobyl_qualified_certificate_or_award"]]'::jsonb
    WHEN 'student_no_budget_stipend' THEN '[["study_and_no_budget_scholarship_certificate"]]'::jsonb
    WHEN 'disability_i_ii' THEN '[["adult_disability_pension_certificate","adult_msec"]]'::jsonb
    WHEN 'lifelong_human_rights_scholar' THEN '[["president_human_rights_scholarship_act"]]'::jsonb
    WHEN 'combat_abroad' THEN '[["competent_combat_certificate"]]'::jsonb
    WHEN 'highest_awards' THEN '[["qualified_award_book_or_competent_certificate"]]'::jsonb
    WHEN 'wwii_or_disabled_combat_abroad' THEN CASE WHEN status='wwii_rear' THEN '[["wwii_rear_work_certificate"]]'::jsonb ELSE '[["competent_combat_certificate"]]'::jsonb END
    WHEN 'nazi_persecution_or_rehabilitated' THEN CASE WHEN status='wartime_forced_detention' THEN '[["nazi_persecution_victim_certificate"]]'::jsonb ELSE '[["competent_persecution_or_rehabilitation_certificate"]]'::jsonb END
    WHEN 'forced_removal' THEN '[["competent_forced_removal_certificate","nazi_persecution_victim_certificate"]]'::jsonb
    WHEN 'leningrad_blockade' THEN '[["competent_blockade_presence_certificate"]]'::jsonb END;
  IF category='wwii_or_disabled_combat_abroad' AND status LIKE 'combat_abroad%' THEN
    requirements:=requirements||'[["adult_disability_pension_certificate","adult_msec"]]'::jsonb; END IF;
  doc_ids:=erp_psp_document_set(co,emp,ground->'document_ids','employee',end_day,requirements,loss_month);
  IF doc_ids IS NULL THEN RETURN erp_psp_candidate(category,wage,reason=>'REQUIRED_DOCUMENTS_NOT_RECEIVED'); END IF;
  factor:=CASE WHEN category IN ('chornobyl_1_2','student_no_budget_stipend','disability_i_ii','lifelong_human_rights_scholar','combat_abroad') THEN 1.5 ELSE 2 END;
  RETURN erp_psp_candidate(category,wage,1664*factor,documents=>doc_ids);
END $$;""",
    r"""CREATE OR REPLACE FUNCTION erp_psp_review_insert() RETURNS trigger LANGUAGE plpgsql AS $$
DECLARE c payroll_psp_claims%ROWTYPE; previous payroll_psp_claims%ROWTYPE; manifest jsonb; ground jsonb;
BEGIN
  PERFORM id FROM companies WHERE id=NEW.company_id FOR UPDATE;
  SELECT * INTO c FROM payroll_psp_claims WHERE company_id=NEW.company_id AND id=NEW.claim_id;
  manifest:=erp_psp_claim_manifest(c);
  PERFORM erp_psp_facts_check(c);
  IF c.id IS NULL OR NEW.reviewed_by=c.created_by OR NEW.reviewed_fingerprint IS DISTINCT FROM c.fingerprint
    OR NEW.document_manifest IS DISTINCT FROM manifest OR NEW.document_manifest_sha256 IS DISTINCT FROM erp_psp_digest(manifest)
    OR NEW.normative_version<>'ua-pcu169-2026-retained-20261128-v1'
    OR NEW.normative_manifest_sha256<>'93eb422cd0eeb3fe3ed07d3f0040bfff73bf64fb5b2f8b6c6297a2f6dab3dd4c'
    OR extract(year FROM NEW.review_month)<>2026 THEN
    RAISE EXCEPTION 'PSP review must independently bind exact native facts and supported normative edition' USING ERRCODE='23514'; END IF;
  IF NEW.decision='approved' THEN
    IF c.event_kind IN ('withdrawal','restoration_evidence') THEN RAISE EXCEPTION 'Unimplemented PSP lifecycle branch' USING ERRCODE='23514'; END IF;
    SELECT p.* INTO previous FROM payroll_psp_claims p JOIN payroll_psp_claim_reviews r ON r.company_id=p.company_id AND r.claim_id=p.id AND r.decision='approved'
      WHERE p.company_id=c.company_id AND p.employee_id=c.employee_id ORDER BY p.revision DESC LIMIT 1;
    IF c.supersedes_id IS DISTINCT FROM previous.id OR (previous.id IS NOT NULL AND c.revision<=previous.revision) THEN
      RAISE EXCEPTION 'PSP approval must extend the exact latest approved facts' USING ERRCODE='23514'; END IF;
    IF previous.id IS NOT NULL THEN PERFORM erp_psp_event_extension(previous.payload->'data',c.payload->'data'); END IF;
    -- Validate every requested ground even when another global fact makes the
    -- complete claim ineligible; a reviewer cannot bless incomplete documents.
    FOR ground IN SELECT value FROM jsonb_array_elements(c.payload#>'{data,facts,grounds}') LOOP
      PERFORM erp_psp_ground(c.company_id,c.employee_id,c.payload#>'{data,facts}',ground,NEW.review_month,0);
    END LOOP;
    PERFORM erp_psp_entitlement(c.company_id,c.employee_id,c.payload#>'{data,facts}',NEW.review_month,0,'[]');
  END IF;
  RETURN NEW;
END $$;""",
    r"""CREATE OR REPLACE FUNCTION erp_psp_event_extension(previous_data jsonb, new_data jsonb) RETURNS void LANGUAGE plpgsql AS $$
DECLARE old_facts jsonb:=previous_data->'facts'; new_facts jsonb:=new_data->'facts'; collection text; item jsonb; prior jsonb; identity_key text;
BEGIN
  IF new_data->>'event_kind' NOT IN ('status_event','violation_notice') THEN RETURN; END IF;
  FOREACH collection IN ARRAY ARRAY['grounds','children'] LOOP
    identity_key:=CASE WHEN collection='grounds' THEN 'category' ELSE 'key' END;
    FOR item IN SELECT value FROM jsonb_array_elements(new_facts->collection) LOOP
      SELECT value INTO prior FROM jsonb_array_elements(old_facts->collection) WHERE value->>identity_key=item->>identity_key;
      IF prior IS NULL OR NOT (item->'document_ids') @> (prior->'document_ids') THEN
        RAISE EXCEPTION 'PSP event-only snapshot removed prior documentary evidence' USING ERRCODE='23514'; END IF;
    END LOOP;
    old_facts:=jsonb_set(old_facts,ARRAY[collection],(SELECT coalesce(jsonb_agg(value-'document_ids' ORDER BY value->>identity_key),'[]') FROM jsonb_array_elements(old_facts->collection)));
    new_facts:=jsonb_set(new_facts,ARRAY[collection],(SELECT coalesce(jsonb_agg(value-'document_ids' ORDER BY value->>identity_key),'[]') FROM jsonb_array_elements(new_facts->collection)));
  END LOOP;
  IF (old_facts-'events') IS DISTINCT FROM (new_facts-'events') OR NOT (new_facts->'events') @> (old_facts->'events') THEN
    RAISE EXCEPTION 'PSP event-only snapshot changed entitlement facts or removed past events' USING ERRCODE='23514'; END IF;
END $$;""",
    r"""CREATE OR REPLACE FUNCTION erp_psp_claim_context(co integer, emp integer, month_day date) RETURNS jsonb LANGUAGE plpgsql AS $$
DECLARE c payroll_psp_claims%ROWTYPE; r payroll_psp_claim_reviews%ROWTYPE; previous payroll_psp_claims%ROWTYPE;
  app_doc payroll_psp_documents%ROWTYPE; manifest jsonb; reference jsonb; lineage jsonb:='[]'; events jsonb:='{}';
  doc_events jsonb:='{}'; child_identities jsonb:='{}'; contributing integer[]:='{}'; base_id integer; anchor_id integer;
  event jsonb; item jsonb; key text; doc_key text; doc_id text; child_key text; end_day date:=(month_day+interval '1 month - 1 day')::date;
BEGIN
  IF extract(day FROM month_day)<>1 THEN RAISE EXCEPTION 'PSP context month must begin on day one' USING ERRCODE='23514'; END IF;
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
    lineage:=lineage||jsonb_build_array(reference);
    IF app_doc.received_on<=end_day AND c.event_kind IN ('application','change','status_event','violation_notice') THEN base_id:=c.id; END IF;
    IF c.event_kind IN ('withdrawal','restoration_evidence') AND c.received_on<=end_day THEN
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
    PERFORM erp_psp_claim_manifest(c); PERFORM erp_psp_facts_check(c);
    IF c.supersedes_id IS DISTINCT FROM anchor_id THEN CONTINUE; END IF;
    SELECT * INTO app_doc FROM payroll_psp_documents WHERE company_id=co AND id=(c.payload#>>'{data,facts,application_document_id}')::integer;
    IF (c.event_kind IN ('application','change') AND app_doc.received_on<=end_day)
      OR (c.event_kind IN ('status_event','violation_notice','withdrawal','restoration_evidence') AND c.received_on<=end_day)
      OR EXISTS (SELECT 1 FROM jsonb_array_elements(c.payload#>'{data,facts,events}') e WHERE erp_psp_event_effective(e)<=month_day
        AND NOT events ? erp_psp_digest(jsonb_build_object('kind',e->'kind','occurred_on',e->'occurred_on','subject_key',e->'subject_key','category',e->'category'))) THEN
      RAISE EXCEPTION 'Pending PSP facts require independent review for this income month' USING ERRCODE='23514'; END IF;
  END LOOP;
  IF base_id IS NOT NULL THEN contributing:=array_append(contributing,base_id); END IF;
  RETURN jsonb_build_object('schema','psp-approved-claim-context-v1','company_id',co,'employee_id',emp,'income_month',month_day,
    'anchor_id',anchor_id,'entitlement_claim_id',base_id,'approved_lineage',lineage,
    'contributing_claims',(SELECT coalesce(jsonb_agg(value ORDER BY ord),'[]') FROM jsonb_array_elements(lineage) WITH ORDINALITY t(value,ord) WHERE (value->>'claim_id')::integer=ANY(contributing)),
    'lifecycle_events',(SELECT coalesce(jsonb_agg(kv.value ORDER BY kv.key COLLATE "C"),'[]') FROM jsonb_each(events) kv));
END $$;""",
    r"""CREATE OR REPLACE FUNCTION erp_tax_policy_source_check(req payroll_tax_policy_correction_requests, require_current boolean) RETURNS void LANGUAGE plpgsql AS $$
DECLARE snap jsonb:=req.source_snapshot::jsonb; item jsonb; actual_ids jsonb; ids jsonb;
  c payroll_calculations%ROWTYPE; p payroll_periods%ROWTYPE; old_scope integer; entry jsonb;
  native_table text; native_key text; actual_count integer; found_row boolean; recognized jsonb; expected_recognition jsonb;
  source_scopes integer[]; actual_native_ids jsonb;
BEGIN
  IF jsonb_typeof(req.payload::jsonb) IS DISTINCT FROM 'object' OR jsonb_typeof(snap) IS DISTINCT FROM 'object'
    OR snap->>'schema' IS NULL OR snap->>'schema' NOT IN ('payroll-tax-policy-source-v1','payroll-tax-policy-source-v2')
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
  IF snap->>'schema'='payroll-tax-policy-source-v1' AND NOT EXISTS (
    SELECT 1 FROM payroll_tax_policy_correction_requests existing WHERE existing.company_id=req.company_id AND existing.id=req.id
      AND existing.source_snapshot::jsonb=snap AND existing.source_sha256=req.source_sha256) THEN
    RAISE EXCEPTION 'Only existing immutable pre-cutover requests may use tax source v1' USING ERRCODE='23514'; END IF;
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
        AND ((snap->>'schema'='payroll-tax-policy-source-v1' AND s.psp_legacy_accepted
          AND NOT (item#>'{statutory,header}') ? 'psp_legacy_accepted'
          AND (to_jsonb(s)-'psp_legacy_accepted')=(to_jsonb(jsonb_populate_record(NULL::payroll_statutory_results,item#>'{statutory,header}'))-'psp_legacy_accepted'))
        OR (snap->>'schema'='payroll-tax-policy-source-v2' AND (item#>'{statutory,header}') ? 'psp_legacy_accepted'
          AND to_jsonb(s)=to_jsonb(jsonb_populate_record(NULL::payroll_statutory_results,item#>'{statutory,header}'))))) THEN
      RAISE EXCEPTION 'Tax-policy original income or statutory evidence differs from frozen source' USING ERRCODE='23514';
    END IF;
    IF jsonb_typeof(item#>'{statutory,lines}') IS DISTINCT FROM 'array'
      OR jsonb_array_length(item#>'{statutory,lines}')<>(SELECT count(DISTINCT value->>'id') FROM jsonb_array_elements(item#>'{statutory,lines}'))
      OR jsonb_array_length(item#>'{statutory,lines}')<>(SELECT count(*) FROM payroll_statutory_result_lines l WHERE l.company_id=c.company_id AND l.payroll_statutory_result_id=(item#>>'{statutory,header,id}')::integer)
      OR EXISTS (SELECT 1 FROM jsonb_array_elements(item#>'{statutory,lines}') e WHERE NOT EXISTS (SELECT 1 FROM payroll_statutory_result_lines l
        WHERE l.company_id=c.company_id AND l.payroll_statutory_result_id=(item#>>'{statutory,header,id}')::integer
        AND to_jsonb(l)=to_jsonb(jsonb_populate_record(NULL::payroll_statutory_result_lines,e))
        AND ((snap->>'schema'='payroll-tax-policy-source-v1' AND l.source_psp_decision_id IS NULL AND NOT e ? 'source_psp_decision_id')
          OR (snap->>'schema'='payroll-tax-policy-source-v2' AND e ? 'source_psp_decision_id')))) THEN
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
  IF snap->>'schema'='payroll-tax-policy-source-v2' THEN
    IF snap->'psp_claim_context' IS DISTINCT FROM erp_psp_claim_context(req.company_id,req.employee_id,p.start_date) THEN
      RAISE EXCEPTION 'Tax source v2 requires exact current independently reviewed PSP claim context' USING ERRCODE='23514'; END IF;
    FOR item IN SELECT value FROM jsonb_array_elements(snap->'calculations') LOOP
      IF NOT item ? 'psp_binding' OR NOT item ? 'psp_decision' THEN
        RAISE EXCEPTION 'Tax source v2 cannot omit PSP binding/decision provenance' USING ERRCODE='23514'; END IF;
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
END $$;""",
)

_FUNCTIONS = (
    r"""CREATE FUNCTION erp_psp_withdrawal_month(c payroll_psp_claims, strict_check boolean DEFAULT true)
RETURNS date LANGUAGE plpgsql AS $$
DECLARE d payroll_psp_documents%ROWTYPE; effective date;
BEGIN
  SELECT * INTO d FROM payroll_psp_documents WHERE company_id=c.company_id AND employee_id=c.employee_id
    AND id=(c.payload#>>'{data,facts,application_document_id}')::integer;
  effective:=d.valid_from;
  IF c.event_kind<>'withdrawal' OR c.supersedes_id IS NULL
    OR c.payload#>'{data,facts,employer_elected}' IS DISTINCT FROM 'false'::jsonb
    OR d.id IS NULL OR d.document_kind<>'application' OR d.subject_key<>'employee'
    OR d.received_on<>c.received_on OR d.valid_to IS NOT NULL OR effective IS NULL
    OR extract(day FROM effective)<>1 OR effective<date_trunc('month',c.received_on)::date THEN
    IF strict_check THEN RAISE EXCEPTION 'Exact signed withdrawal with explicit prospective month required' USING ERRCODE='23514'; END IF;
    RETURN NULL;
  END IF;
  RETURN effective;
END $$;""",
    r"""CREATE FUNCTION erp_psp_recalc_final_month(req payroll_tax_policy_correction_requests, p payroll_periods)
RETURNS boolean LANGUAGE plpgsql AS $$
DECLARE b jsonb:=req.payload::jsonb->'recalculation_basis'; ended employment_contracts%ROWTYPE; ending date:=(b->>'trigger_date')::date;
BEGIN
  IF b#>>'{command,trigger,kind}' IS DISTINCT FROM 'termination' THEN RETURN false; END IF;
  SELECT * INTO ended FROM employment_contracts WHERE company_id=req.company_id AND employee_id=req.employee_id
    AND id=(b#>>'{command,trigger,employment_contract_id}')::integer;
  -- Complete known income is a bounded implementation prerequisite, not a
  -- statutory claim that all simultaneous employments must end together.
  RETURN coalesce(ended.status='ended' AND ended.end_date=ending AND ending BETWEEN p.start_date AND p.end_date
    AND (req.payload->>'correction_date')::date>=ending
    AND NOT EXISTS (SELECT 1 FROM employment_contracts ec WHERE ec.company_id=req.company_id AND ec.employee_id=req.employee_id
      AND ec.status<>'cancelled' AND ec.start_date<=p.end_date AND (ec.end_date IS NULL OR ec.end_date>=p.start_date)
      AND (ec.status<>'ended' OR ec.end_date>ending)),false);
END $$;""",
    r"""CREATE FUNCTION erp_psp_recalc_basis_check(req payroll_tax_policy_correction_requests)
RETURNS void LANGUAGE plpgsql AS $$
DECLARE b jsonb:=req.payload::jsonb->'recalculation_basis'; cmd jsonb:=b->'command'; t jsonb:=cmd->'trigger';
  member jsonb; target jsonb; seen integer[]:='{}'; wanted_months date[]; actual_periods jsonb; actual_months date[];
  through_day date; ending date; co integer:=req.company_id; emp integer:=req.employee_id; year_no integer;
  ended employment_contracts%ROWTYPE; latest payroll_psp_claims%ROWTYPE; effective date; selected_ids jsonb;
BEGIN
  IF b IS NULL THEN RETURN; END IF;
  IF NOT erp_psp_keys(req.payload::jsonb,ARRAY['calculation_id','request_key','reason','correction_date','evidence_reference','evidence_date','changes','recalculation_basis'])
    OR NOT erp_psp_keys(b,ARRAY['version','command','trigger_date','members'])
    OR b->>'version' IS DISTINCT FROM 'psp-recalculation-basis-v1'
    OR NOT erp_psp_keys(cmd,ARRAY['employee_id','request_key','reason','correction_date','trigger'])
    OR NOT erp_psp_keys(t,ARRAY['kind','tax_year','through_month','payroll_period_ids','claim_id','employment_contract_id'])
    OR NOT erp_psp_keys(req.payload::jsonb->'changes',ARRAY['profiles','rules'])
    OR req.payload::jsonb#>'{changes,profiles}' IS DISTINCT FROM '[]'::jsonb
    OR req.payload::jsonb#>'{changes,rules}' IS DISTINCT FROM '[]'::jsonb
    OR req.source_snapshot->>'schema' IS DISTINCT FROM 'payroll-tax-policy-source-v2'
    OR jsonb_typeof(cmd->'employee_id') IS DISTINCT FROM 'number' OR cmd->>'employee_id' !~ '^[1-9][0-9]*$'
    OR (cmd->>'employee_id')::integer IS DISTINCT FROM emp
    OR jsonb_typeof(cmd->'request_key') IS DISTINCT FROM 'string' OR length(cmd->>'request_key') NOT BETWEEN 1 AND 65
    OR cmd->>'request_key'<>trim(cmd->>'request_key')
    OR jsonb_typeof(cmd->'reason') IS DISTINCT FROM 'string' OR length(cmd->>'reason') NOT BETWEEN 10 AND 2000
    OR cmd->>'reason'<>trim(cmd->>'reason')
    OR cmd->>'reason' IS DISTINCT FROM req.payload->>'reason'
    OR jsonb_typeof(cmd->'correction_date') IS DISTINCT FROM 'string' OR cmd->>'correction_date' !~ '^[0-9]{4}-[0-9]{2}-[0-9]{2}$'
    OR jsonb_typeof(b->'trigger_date') IS DISTINCT FROM 'string' OR b->>'trigger_date' !~ '^[0-9]{4}-[0-9]{2}-[0-9]{2}$'
    OR jsonb_typeof(t->'through_month') IS DISTINCT FROM 'string' OR t->>'through_month' !~ '^[0-9]{4}-[0-9]{2}-[0-9]{2}$'
    OR cmd->>'correction_date' IS DISTINCT FROM req.payload->>'correction_date'
    OR b->>'trigger_date' IS DISTINCT FROM req.payload->>'evidence_date'
    OR req.request_key IS DISTINCT FROM (cmd->>'request_key')||':psp:'||req.payroll_period_id
    OR req.payload->>'evidence_reference' IS DISTINCT FROM 'PCU169:'||(t->>'kind')||':'||(cmd->>'request_key')
    OR t->>'kind' IS NULL OR t->>'kind' NOT IN ('annual','employer_change','termination','claim_revision')
    OR t->'tax_year' IS DISTINCT FROM '2026'::jsonb
    OR jsonb_typeof(b->'members') IS DISTINCT FROM 'array' OR jsonb_array_length(b->'members') NOT BETWEEN 1 AND 12
    OR jsonb_typeof(t->'payroll_period_ids') IS DISTINCT FROM 'array'
    OR jsonb_typeof(t->'claim_id') NOT IN ('number','null') OR jsonb_typeof(t->'employment_contract_id') NOT IN ('number','null') THEN
    RAISE EXCEPTION 'PSP recalculation requires exact typed native batch basis and empty policy changes' USING ERRCODE='23514'; END IF;
  through_day:=(t->>'through_month')::date; year_no:=(t->>'tax_year')::integer; ending:=(b->>'trigger_date')::date;
  IF through_day IS NULL OR extract(day FROM through_day)<>1 OR extract(year FROM through_day)<>year_no OR ending IS NULL
    OR ending>(cmd->>'correction_date')::date THEN
    RAISE EXCEPTION 'PSP recalculation dates differ from supported tax year and trigger' USING ERRCODE='23514'; END IF;
  IF t->>'kind' IN ('employer_change','claim_revision') THEN
    IF t->>'claim_id' IS NULL OR t->>'claim_id' !~ '^[1-9][0-9]*$' OR t->'employment_contract_id'<>'null'::jsonb THEN
      RAISE EXCEPTION 'PSP documentary trigger requires only its exact native claim' USING ERRCODE='23514'; END IF;
    SELECT c.* INTO latest FROM payroll_psp_claims c JOIN payroll_psp_claim_reviews r
      ON r.company_id=c.company_id AND r.claim_id=c.id AND r.decision='approved'
      WHERE c.company_id=co AND c.employee_id=emp ORDER BY c.revision DESC LIMIT 1;
    IF latest.id IS DISTINCT FROM (t->>'claim_id')::integer OR latest.received_on<>ending THEN
      RAISE EXCEPTION 'PSP trigger differs from latest approved native claim and actual receipt' USING ERRCODE='23514'; END IF;
    PERFORM erp_psp_claim_context(co,emp,through_day);
    IF t->>'kind'='employer_change' THEN
      effective:=erp_psp_withdrawal_month(latest);
      IF through_day<>(effective-interval '1 month')::date THEN
        RAISE EXCEPTION 'Employer change must include last month of actual PSP use' USING ERRCODE='23514'; END IF;
    END IF;
  ELSIF t->>'kind'='termination' THEN
    IF t->'claim_id'<>'null'::jsonb OR t->>'employment_contract_id' IS NULL OR t->>'employment_contract_id' !~ '^[1-9][0-9]*$' THEN
      RAISE EXCEPTION 'Termination trigger requires only its exact native contract' USING ERRCODE='23514'; END IF;
    SELECT * INTO ended FROM employment_contracts WHERE company_id=co AND employee_id=emp AND id=(t->>'employment_contract_id')::integer;
    IF ended.id IS NULL OR ended.status<>'ended' OR ended.end_date IS DISTINCT FROM ending
      OR date_trunc('month',ending)::date<>through_day
      OR EXISTS (SELECT 1 FROM employment_contracts ec WHERE ec.company_id=co AND ec.employee_id=emp AND ec.status<>'cancelled'
        AND ec.start_date<=ending AND (ec.end_date IS NULL OR ec.end_date>ending)) THEN
      RAISE EXCEPTION 'Supported complete final settlement requires the proved ended employment episode' USING ERRCODE='23514'; END IF;
  ELSE
    IF t->'claim_id'<>'null'::jsonb OR t->'employment_contract_id'<>'null'::jsonb
      OR extract(month FROM through_day)<>12 OR ending<>make_date(year_no,12,31) THEN
      RAISE EXCEPTION 'Annual PSP recalculation must include the final statutory year month' USING ERRCODE='23514'; END IF;
  END IF;
  SELECT array_agg(month_day::date ORDER BY month_day) INTO wanted_months
    FROM generate_series(make_date(year_no,1,1),through_day,interval '1 month') AS generated(month_day)
    WHERE EXISTS (SELECT 1 FROM employment_contracts ec WHERE ec.company_id=co AND ec.employee_id=emp AND ec.status<>'cancelled'
      AND ec.start_date<=(month_day+interval '1 month - 1 day')::date AND (ec.end_date IS NULL OR ec.end_date>=month_day::date));
  SELECT jsonb_agg(p.id ORDER BY p.id),array_agg(p.start_date ORDER BY p.start_date) INTO actual_periods,actual_months
    FROM payroll_periods p WHERE p.company_id=co AND p.start_date=ANY(wanted_months);
  IF wanted_months IS NULL OR actual_months IS DISTINCT FROM wanted_months OR actual_periods IS DISTINCT FROM t->'payroll_period_ids'
    OR EXISTS (SELECT 1 FROM payroll_periods p WHERE p.company_id=co AND p.start_date=ANY(wanted_months)
      AND p.end_date<>(p.start_date+interval '1 month - 1 day')::date) THEN
    RAISE EXCEPTION 'PSP recalculation must include every actual employed calendar month, including zero pay' USING ERRCODE='23514'; END IF;
  FOR member IN SELECT value FROM jsonb_array_elements(b->'members') LOOP
    IF NOT erp_psp_keys(member,ARRAY['payroll_period_id','calculation_ids','source_sha256'])
      OR jsonb_typeof(member->'payroll_period_id') IS DISTINCT FROM 'number' OR member->>'payroll_period_id' !~ '^[1-9][0-9]*$'
      OR jsonb_typeof(member->'calculation_ids') IS DISTINCT FROM 'array' OR jsonb_array_length(member->'calculation_ids')=0
      OR jsonb_typeof(member->'source_sha256') IS DISTINCT FROM 'string' OR member->>'source_sha256' !~ '^[0-9a-f]{64}$'
      OR EXISTS (SELECT 1 FROM jsonb_array_elements(member->'calculation_ids') z WHERE jsonb_typeof(z)<>'number' OR z::text !~ '^[1-9][0-9]*$')
      OR member->'calculation_ids' IS DISTINCT FROM (SELECT jsonb_agg(DISTINCT value::integer ORDER BY value::integer) FROM jsonb_array_elements_text(member->'calculation_ids')) THEN
      RAISE EXCEPTION 'PSP batch member must contain exact distinct native calculation IDs and source SHA' USING ERRCODE='23514'; END IF;
    seen:=array_append(seen,(member->>'payroll_period_id')::integer);
    IF (member->>'payroll_period_id')::integer=req.payroll_period_id THEN target:=member; END IF;
  END LOOP;
  IF to_jsonb(seen) IS DISTINCT FROM actual_periods OR target IS NULL
    OR target->'calculation_ids' IS DISTINCT FROM req.source_snapshot::jsonb->'calculation_ids'
    OR target->>'source_sha256' IS DISTINCT FROM req.source_sha256
    OR req.calculation_id IS DISTINCT FROM (target#>>'{calculation_ids,0}')::integer THEN
    RAISE EXCEPTION 'PSP monthly request differs from its complete exact source batch' USING ERRCODE='23514'; END IF;
END $$;""",
    r"""CREATE FUNCTION erp_psp_recalc_batch_complete() RETURNS trigger LANGUAGE plpgsql AS $$
DECLARE req payroll_tax_policy_correction_requests%ROWTYPE; peer payroll_tax_policy_correction_requests%ROWTYPE;
  review payroll_tax_policy_correction_reviews%ROWTYPE; first_review payroll_tax_policy_correction_reviews%ROWTYPE;
  app payroll_sick_correction_applications%ROWTYPE; b jsonb; member jsonb; original jsonb; changed boolean:=false;
  co integer:=NEW.company_id; wanted_key text;
BEGIN
  IF TG_TABLE_NAME='payroll_tax_policy_correction_reviews' THEN
    SELECT * INTO req FROM payroll_tax_policy_correction_requests WHERE company_id=co AND id=NEW.request_id;
  ELSE
    SELECT q.* INTO req FROM payroll_tax_policy_correction_requests q JOIN payroll_tax_policy_correction_reviews r
      ON r.company_id=q.company_id AND r.request_id=q.id WHERE q.company_id=co AND r.application_id=NEW.id;
  END IF;
  b:=req.payload::jsonb->'recalculation_basis'; IF b IS NULL THEN RETURN NEW; END IF;
  PERFORM erp_psp_recalc_basis_check(req);
  SELECT * INTO first_review FROM payroll_tax_policy_correction_reviews WHERE company_id=co AND request_id=req.id;
  FOR member IN SELECT value FROM jsonb_array_elements(b->'members') LOOP
    wanted_key:=(b#>>'{command,request_key}')||':psp:'||(member->>'payroll_period_id');
    SELECT * INTO peer FROM payroll_tax_policy_correction_requests WHERE company_id=co AND request_key=wanted_key;
    SELECT * INTO review FROM payroll_tax_policy_correction_reviews WHERE company_id=co AND request_id=peer.id;
    SELECT * INTO app FROM payroll_sick_correction_applications WHERE company_id=co AND id=review.application_id;
    IF peer.id IS NULL OR peer.employee_id<>req.employee_id OR peer.payroll_period_id<>(member->>'payroll_period_id')::integer
      OR peer.payload::jsonb->'recalculation_basis' IS DISTINCT FROM b OR peer.source_sha256 IS DISTINCT FROM member->>'source_sha256'
      OR peer.source_snapshot::jsonb->'calculation_ids' IS DISTINCT FROM member->'calculation_ids'
      OR review.id IS NULL OR review.creation_xid<>txid_current() OR first_review.creation_xid<>txid_current()
      OR review.reviewed_by IS DISTINCT FROM first_review.reviewed_by OR review.reviewed_by=peer.created_by
      OR review.reviewed_fingerprint IS DISTINCT FROM peer.fingerprint OR review.reviewed_source_sha256 IS DISTINCT FROM peer.source_sha256
      OR app.id IS NULL OR app.source_kind<>'tax_policy' OR app.created_by<>peer.created_by
      OR app.correction_date<>(b#>>'{command,correction_date}')::date THEN
      RAISE EXCEPTION 'Mandatory PSP recalculation requires every source month in one independent atomic review transaction' USING ERRCODE='23514'; END IF;
    PERFORM erp_tax_policy_source_check(peer,false);
    PERFORM erp_tax_policy_application_check(app.id,co);
    IF b#>>'{command,trigger,kind}'='claim_revision' THEN
      FOR original IN SELECT value FROM jsonb_array_elements(peer.source_snapshot::jsonb->'calculations') LOOP
        changed:=changed OR original->'psp_decision'='null'::jsonb
          OR original#>'{psp_decision,source_snapshot,claim}' IS DISTINCT FROM peer.source_snapshot::jsonb->'psp_claim_context';
      END LOOP;
    END IF;
  END LOOP;
  IF b#>>'{command,trigger,kind}'='claim_revision' AND NOT changed THEN
    RAISE EXCEPTION 'PSP claim-revision batch must prove a changed approved documentary context' USING ERRCODE='23514'; END IF;
  RETURN NEW;
END $$;""",
    r"""CREATE OR REPLACE FUNCTION erp_psp_ground(co integer, emp integer, facts jsonb, ground jsonb, month_day date, wage numeric)
RETURNS jsonb LANGUAGE plpgsql AS $$
DECLARE category text:=ground->>'category'; end_day date:=(month_day+interval '1 month - 1 day')::date;
  regained boolean:=false; source_docs jsonb:=ground->'document_ids';
  event jsonb; child jsonb; requirements jsonb; doc_ids jsonb; all_docs jsonb:='[]'; keys jsonb:='[]';
  child_key text; child_count integer:=0; wanted jsonb:=ground->'child_keys'; relation text; status text:=ground->>'status';
  loss_month boolean:=false; birthday16 date; birthday18 date; factor numeric; lim numeric:=4660; required_status text[];
BEGIN
  IF category NOT IN ('base','children_two_plus','single_parent_child','disabled_child','chornobyl_1_2','student_no_budget_stipend',
    'disability_i_ii','lifelong_human_rights_scholar','combat_abroad','highest_awards','wwii_or_disabled_combat_abroad',
    'nazi_persecution_or_rehabilitated','forced_removal','leningrad_blockade') OR category IS NULL THEN
    RAISE EXCEPTION 'Unknown PSP category' USING ERRCODE='23514';
  END IF;
  IF (ground->>'began_on')::date>end_day THEN RETURN erp_psp_candidate(category,wage,reason=>'STATUS_NOT_STARTED'); END IF;
  FOR event IN SELECT value FROM jsonb_array_elements(facts->'events') WHERE value->>'kind'='status_lost' AND value->>'category'=category LOOP
    IF category IN ('base','children_two_plus','single_parent_child','disabled_child') THEN
      RAISE EXCEPTION 'Unclassified PSP status-loss rule' USING ERRCODE='23514';
    END IF;
    IF (ground->>'began_on')::date=(event->>'occurred_on')::date THEN
      RAISE EXCEPTION 'Same-day status loss and reacquisition need a proved ordering' USING ERRCODE='23514'; END IF;
    IF (ground->>'began_on')::date>(event->>'occurred_on')::date THEN regained:=true; CONTINUE; END IF;
    IF date_trunc('month',(event->>'occurred_on')::date)<month_day THEN
      RETURN erp_psp_candidate(category,wage,reason=>'STATUS_LOST_PREVIOUS_MONTH');
    END IF;
    loss_month:=loss_month OR date_trunc('month',(event->>'occurred_on')::date)=month_day;
  END LOOP;
  IF category='base' THEN RETURN erp_psp_candidate(category,wage,1664); END IF;
  IF category IN ('children_two_plus','single_parent_child','disabled_child') THEN
    IF wanted='[]'::jsonb THEN SELECT coalesce(jsonb_agg(value->>'key' ORDER BY ord),'[]') INTO wanted
      FROM jsonb_array_elements(facts->'children') WITH ORDINALITY t(value,ord); END IF;
    IF jsonb_array_length(wanted)<>(SELECT count(DISTINCT value) FROM jsonb_array_elements_text(wanted))
      OR EXISTS (SELECT 1 FROM jsonb_array_elements_text(wanted) k WHERE NOT EXISTS (
        SELECT 1 FROM jsonb_array_elements(facts->'children') c WHERE c->>'key'=k)) THEN
      RAISE EXCEPTION 'Invalid PSP child membership' USING ERRCODE='23514';
    END IF;
    FOR child IN SELECT value FROM jsonb_array_elements(facts->'children') WHERE wanted @> jsonb_build_array(value->>'key') LOOP
      child_key:=child->>'key'; relation:=child->>'relationship';
      IF relation IS NULL OR relation NOT IN ('parent','guardian','trustee') THEN RAISE EXCEPTION 'Unclassified child relationship' USING ERRCODE='23514'; END IF;
      IF NOT (child->>'was_maintained_in_eligible_period')::boolean OR (child->>'born_on')::date>end_day
        OR extract(year FROM (child->>'born_on')::date)+18<extract(year FROM month_day)
        OR (category='disabled_child' AND NOT (child->>'disabled_during_eligible_period')::boolean) THEN CONTINUE; END IF;
      IF EXISTS (SELECT 1 FROM jsonb_array_elements(facts->'events') e WHERE e->>'subject_key'=child_key
        AND date_trunc('month',(e->>'occurred_on')::date)<=month_day
        AND ((e->>'kind'='child_death' AND extract(year FROM (e->>'occurred_on')::date)<extract(year FROM month_day))
          OR e->>'kind' IN ('parent_rights_lost','child_state_maintenance','child_cadet_state_maintenance'))) THEN CONTINUE; END IF;
      IF category='disabled_child' AND EXISTS (SELECT 1 FROM jsonb_array_elements(facts->'events') e
        WHERE e->>'subject_key'=child_key AND e->>'kind'='child_disability_ended' AND date_trunc('month',(e->>'occurred_on')::date)<=month_day) THEN
        RAISE EXCEPTION 'Unclassified child disability end month' USING ERRCODE='23514';
      END IF;
      requirements:='[["birth_or_parentage_or_foreign_age"]]';
      IF relation IN ('guardian','trustee') THEN requirements:=requirements||'[["guardianship_order"]]'::jsonb; END IF;
      IF category='disabled_child' THEN
        birthday16:=((child->>'born_on')::date+interval '16 years')::date;
        IF date_trunc('month',birthday16)=month_day AND extract(day FROM birthday16)<>1 THEN
          RAISE EXCEPTION 'Unverified midmonth child medical transition' USING ERRCODE='23514';
        END IF;
        requirements:=requirements||CASE WHEN end_day<birthday16 THEN '[["child_under16_moh_conclusion"]]'::jsonb
          ELSE '[["child_pension_certificate","child16_18_msec"]]'::jsonb END;
      END IF;
      birthday18:=((child->>'born_on')::date+interval '18 years')::date;
      doc_ids:=erp_psp_document_set(co,emp,child->'document_ids',child_key,end_day,requirements,false,birthday18);
      IF doc_ids IS NULL THEN CONTINUE; END IF;
      keys:=keys||jsonb_build_array(child_key); all_docs:=all_docs||doc_ids; child_count:=child_count+1;
    END LOOP;
    IF category='children_two_plus' AND child_count<2 THEN RETURN erp_psp_candidate(category,wage,reason=>'FEWER_THAN_TWO_ELIGIBLE_CHILDREN'); END IF;
    IF child_count=0 THEN RETURN erp_psp_candidate(category,wage,reason=>'NO_ELIGIBLE_CHILDREN'); END IF;
    IF category='single_parent_child' THEN
      IF status IS NULL OR status NOT IN ('single_mother','single_father','widow','widower','guardian','trustee') THEN
        RETURN erp_psp_candidate(category,wage,reason=>'SINGLE_PARENT_STATUS_NOT_CONFIRMED'); END IF;
      IF ground->>'not_in_registered_marriage' IS NULL THEN RAISE EXCEPTION 'Marital status fact required' USING ERRCODE='23514'; END IF;
      IF NOT (ground->>'not_in_registered_marriage')::boolean THEN
        IF status IN ('widow','widower') THEN RAISE EXCEPTION 'Unclassified remarriage cessation month' USING ERRCODE='23514'; END IF;
        RETURN erp_psp_candidate(category,wage,reason=>'REGISTERED_MARRIAGE_EXCLUDES_SINGLE_PARENT_STATUS');
      END IF;
      IF EXISTS (SELECT 1 FROM jsonb_array_elements(facts->'children') c WHERE keys @> jsonb_build_array(c->>'key')
        AND c->>'relationship' IS DISTINCT FROM CASE WHEN status IN ('guardian','trustee') THEN status ELSE 'parent' END)
        OR EXISTS (SELECT 1 FROM jsonb_array_elements(facts->'events') e WHERE e->>'kind'='remarriage' AND date_trunc('month',(e->>'occurred_on')::date)<=month_day) THEN
        RAISE EXCEPTION 'Single-parent relationship or remarriage requires factual resolution' USING ERRCODE='23514';
      END IF;
      requirements:='[["passport"]]';
      IF status IN ('widow','widower') THEN requirements:=requirements||'[["marriage_certificate"],["spouse_death_certificate"]]'::jsonb; END IF;
      doc_ids:=erp_psp_document_set(co,emp,ground->'document_ids','employee',end_day,requirements);
      IF doc_ids IS NULL THEN RETURN erp_psp_candidate(category,wage,reason=>'REQUIRED_DOCUMENTS_NOT_RECEIVED'); END IF;
      all_docs:=all_docs||doc_ids;
    END IF;
    IF (facts->>'threshold_multiplier_elected')::boolean THEN lim:=4660*child_count; END IF;
    factor:=CASE WHEN category='children_two_plus' THEN 1 ELSE 1.5 END;
    RETURN erp_psp_candidate(category,wage,1664*factor*child_count,lim,'ELIGIBLE',
      (SELECT jsonb_agg(value ORDER BY value) FROM jsonb_array_elements(keys)),
      (SELECT coalesce(jsonb_agg(DISTINCT value ORDER BY value),'[]') FROM jsonb_array_elements(all_docs)));
  END IF;
  required_status:=CASE category
    WHEN 'chornobyl_1_2' THEN ARRAY['category_1','category_2','qualified_presidium_award']
    WHEN 'student_no_budget_stipend' THEN ARRAY['student_no_budget_scholarship']
    WHEN 'disability_i_ii' THEN ARRAY['group_i','group_ii']
    WHEN 'lifelong_human_rights_scholar' THEN ARRAY['presidential_lifelong_human_rights_scholarship']
    WHEN 'combat_abroad' THEN ARRAY['combat_abroad_after_wwii_law3551']
    WHEN 'highest_awards' THEN ARRAY['hero_ukraine','hero_ussr','hero_socialist_labour','full_glory_order','full_labour_glory_order','four_or_more_courage_medals']
    WHEN 'wwii_or_disabled_combat_abroad' THEN ARRAY['wwii_combat','wwii_rear','combat_abroad_after_wwii_disability_i','combat_abroad_after_wwii_disability_ii']
    WHEN 'nazi_persecution_or_rehabilitated' THEN ARRAY['concentration_camp_or_ghetto','wartime_forced_detention','repressed','rehabilitated']
    WHEN 'forced_removal' THEN ARRAY['wwii_ussr_forced_removal_qualified_destination']
    WHEN 'leningrad_blockade' THEN ARRAY['leningrad_19410908_19440127'] END;
  IF status IS NULL OR NOT status=ANY(required_status) THEN RETURN erp_psp_candidate(category,wage,reason=>'CATEGORY_STATUS_NOT_CONFIRMED'); END IF;
  requirements:=CASE category
    WHEN 'chornobyl_1_2' THEN '[["chornobyl_qualified_certificate_or_award"]]'::jsonb
    WHEN 'student_no_budget_stipend' THEN '[["study_and_no_budget_scholarship_certificate"]]'::jsonb
    WHEN 'disability_i_ii' THEN '[["adult_disability_pension_certificate","adult_msec"]]'::jsonb
    WHEN 'lifelong_human_rights_scholar' THEN '[["president_human_rights_scholarship_act"]]'::jsonb
    WHEN 'combat_abroad' THEN '[["competent_combat_certificate"]]'::jsonb
    WHEN 'highest_awards' THEN '[["qualified_award_book_or_competent_certificate"]]'::jsonb
    WHEN 'wwii_or_disabled_combat_abroad' THEN CASE WHEN status='wwii_rear' THEN '[["wwii_rear_work_certificate"]]'::jsonb ELSE '[["competent_combat_certificate"]]'::jsonb END
    WHEN 'nazi_persecution_or_rehabilitated' THEN CASE WHEN status='wartime_forced_detention' THEN '[["nazi_persecution_victim_certificate"]]'::jsonb ELSE '[["competent_persecution_or_rehabilitation_certificate"]]'::jsonb END
    WHEN 'forced_removal' THEN '[["competent_forced_removal_certificate","nazi_persecution_victim_certificate"]]'::jsonb
    WHEN 'leningrad_blockade' THEN '[["competent_blockade_presence_certificate"]]'::jsonb END;
  IF category='wwii_or_disabled_combat_abroad' AND status LIKE 'combat_abroad%' THEN
    requirements:=requirements||'[["adult_disability_pension_certificate","adult_msec"]]'::jsonb; END IF;
  IF regained THEN
    SELECT coalesce(jsonb_agg(d.id ORDER BY d.id),'[]') INTO source_docs FROM payroll_psp_documents d
      WHERE d.company_id=co AND d.employee_id=emp AND source_docs @> jsonb_build_array(d.id)
      AND d.valid_from=(ground->>'began_on')::date;
    IF source_docs='[]'::jsonb THEN RAISE EXCEPTION 'New category status requires new applicable documentary proof' USING ERRCODE='23514'; END IF;
  END IF;
  doc_ids:=erp_psp_document_set(co,emp,source_docs,'employee',end_day,requirements,loss_month);
  IF doc_ids IS NULL THEN RETURN erp_psp_candidate(category,wage,reason=>'REQUIRED_DOCUMENTS_NOT_RECEIVED'); END IF;
  factor:=CASE WHEN category IN ('chornobyl_1_2','student_no_budget_stipend','disability_i_ii','lifelong_human_rights_scholar','combat_abroad') THEN 1.5 ELSE 2 END;
  RETURN erp_psp_candidate(category,wage,1664*factor,documents=>doc_ids);
END $$;""",
    r"""CREATE OR REPLACE FUNCTION erp_psp_review_insert() RETURNS trigger LANGUAGE plpgsql AS $$
DECLARE c payroll_psp_claims%ROWTYPE; previous payroll_psp_claims%ROWTYPE; manifest jsonb; ground jsonb;
BEGIN
  PERFORM id FROM companies WHERE id=NEW.company_id FOR UPDATE;
  SELECT * INTO c FROM payroll_psp_claims WHERE company_id=NEW.company_id AND id=NEW.claim_id;
  manifest:=erp_psp_claim_manifest(c);
  PERFORM erp_psp_facts_check(c);
  IF c.id IS NULL OR NEW.reviewed_by=c.created_by OR NEW.reviewed_fingerprint IS DISTINCT FROM c.fingerprint
    OR NEW.document_manifest IS DISTINCT FROM manifest OR NEW.document_manifest_sha256 IS DISTINCT FROM erp_psp_digest(manifest)
    OR NEW.normative_version<>'ua-pcu169-2026-retained-20261128-v1'
    OR NEW.normative_manifest_sha256<>'93eb422cd0eeb3fe3ed07d3f0040bfff73bf64fb5b2f8b6c6297a2f6dab3dd4c'
    OR extract(year FROM NEW.review_month)<>2026 THEN
    RAISE EXCEPTION 'PSP review must independently bind exact native facts and supported normative edition' USING ERRCODE='23514'; END IF;
  IF NEW.decision='approved' THEN
    IF c.event_kind='restoration_evidence' THEN RAISE EXCEPTION 'Unimplemented PSP lifecycle branch' USING ERRCODE='23514'; END IF;
    SELECT p.* INTO previous FROM payroll_psp_claims p JOIN payroll_psp_claim_reviews r ON r.company_id=p.company_id AND r.claim_id=p.id AND r.decision='approved'
      WHERE p.company_id=c.company_id AND p.employee_id=c.employee_id ORDER BY p.revision DESC LIMIT 1;
    IF c.supersedes_id IS DISTINCT FROM previous.id OR (previous.id IS NOT NULL AND c.revision<=previous.revision) THEN
      RAISE EXCEPTION 'PSP approval must extend the exact latest approved facts' USING ERRCODE='23514'; END IF;
    IF previous.id IS NOT NULL THEN PERFORM erp_psp_event_extension(previous.payload->'data',c.payload->'data'); END IF;
    -- Validate every requested ground even when another global fact makes the
    -- complete claim ineligible; a reviewer cannot bless incomplete documents.
    IF c.event_kind='withdrawal' THEN PERFORM erp_psp_withdrawal_month(c);
    ELSE
    FOR ground IN SELECT value FROM jsonb_array_elements(c.payload#>'{data,facts,grounds}') LOOP
      PERFORM erp_psp_ground(c.company_id,c.employee_id,c.payload#>'{data,facts}',ground,NEW.review_month,0);
    END LOOP;
    END IF;
    PERFORM erp_psp_entitlement(c.company_id,c.employee_id,c.payload#>'{data,facts}',NEW.review_month,0,'[]');
  END IF;
  RETURN NEW;
END $$;""",
    r"""CREATE OR REPLACE FUNCTION erp_psp_event_extension(previous_data jsonb, new_data jsonb) RETURNS void LANGUAGE plpgsql AS $$
DECLARE old_facts jsonb:=previous_data->'facts'; new_facts jsonb:=new_data->'facts'; collection text; item jsonb; prior jsonb; identity_key text;
BEGIN
  IF new_data->>'event_kind' IN ('application','change') THEN
    IF old_facts->'application_document_id'=new_facts->'application_document_id'
      AND (old_facts-'events') IS DISTINCT FROM (new_facts-'events') THEN
      RAISE EXCEPTION 'Changed entitlement requires a new actual application' USING ERRCODE='23514'; END IF;
    RETURN;
  END IF;
  IF new_data->>'event_kind'='withdrawal' THEN
    IF old_facts->'application_document_id'=new_facts->'application_document_id'
      OR new_facts->'employer_elected' IS DISTINCT FROM 'false'::jsonb
      OR (old_facts-ARRAY['application_document_id','employer_elected']) IS DISTINCT FROM
         (new_facts-ARRAY['application_document_id','employer_elected']) THEN
      RAISE EXCEPTION 'Withdrawal must retain facts and use its own signed statement' USING ERRCODE='23514'; END IF;
    RETURN;
  END IF;
  IF new_data->>'event_kind' NOT IN ('status_event','violation_notice') THEN RETURN; END IF;
  FOREACH collection IN ARRAY ARRAY['grounds','children'] LOOP
    identity_key:=CASE WHEN collection='grounds' THEN 'category' ELSE 'key' END;
    FOR item IN SELECT value FROM jsonb_array_elements(new_facts->collection) LOOP
      SELECT value INTO prior FROM jsonb_array_elements(old_facts->collection) WHERE value->>identity_key=item->>identity_key;
      IF prior IS NULL OR NOT (item->'document_ids') @> (prior->'document_ids') THEN
        RAISE EXCEPTION 'PSP event-only snapshot removed prior documentary evidence' USING ERRCODE='23514'; END IF;
    END LOOP;
    old_facts:=jsonb_set(old_facts,ARRAY[collection],(SELECT coalesce(jsonb_agg(value-'document_ids' ORDER BY value->>identity_key),'[]') FROM jsonb_array_elements(old_facts->collection)));
    new_facts:=jsonb_set(new_facts,ARRAY[collection],(SELECT coalesce(jsonb_agg(value-'document_ids' ORDER BY value->>identity_key),'[]') FROM jsonb_array_elements(new_facts->collection)));
  END LOOP;
  IF (old_facts-'events') IS DISTINCT FROM (new_facts-'events') OR NOT (new_facts->'events') @> (old_facts->'events') THEN
    RAISE EXCEPTION 'PSP event-only snapshot changed entitlement facts or removed past events' USING ERRCODE='23514'; END IF;
END $$;""",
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
    r"""CREATE OR REPLACE FUNCTION erp_tax_policy_source_check(req payroll_tax_policy_correction_requests, require_current boolean) RETURNS void LANGUAGE plpgsql AS $$
DECLARE snap jsonb:=req.source_snapshot::jsonb; item jsonb; actual_ids jsonb; ids jsonb;
  c payroll_calculations%ROWTYPE; p payroll_periods%ROWTYPE; old_scope integer; entry jsonb;
  native_table text; native_key text; actual_count integer; found_row boolean; recognized jsonb; expected_recognition jsonb;
  source_scopes integer[]; actual_native_ids jsonb;
BEGIN
  IF jsonb_typeof(req.payload::jsonb) IS DISTINCT FROM 'object' OR jsonb_typeof(snap) IS DISTINCT FROM 'object'
    OR snap->>'schema' IS NULL OR snap->>'schema' NOT IN ('payroll-tax-policy-source-v1','payroll-tax-policy-source-v2')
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
  IF snap->>'schema'='payroll-tax-policy-source-v1' AND NOT EXISTS (
    SELECT 1 FROM payroll_tax_policy_correction_requests existing WHERE existing.company_id=req.company_id AND existing.id=req.id
      AND existing.source_snapshot::jsonb=snap AND existing.source_sha256=req.source_sha256) THEN
    RAISE EXCEPTION 'Only existing immutable pre-cutover requests may use tax source v1' USING ERRCODE='23514'; END IF;
  SELECT * INTO p FROM payroll_periods WHERE company_id=req.company_id AND id=req.payroll_period_id;
  PERFORM erp_psp_recalc_basis_check(req);
  IF p.id IS NULL OR ((req.payload->>'correction_date')::date < p.end_date AND NOT erp_psp_recalc_final_month(req,p))
    OR (req.payload->>'evidence_date')::date > (req.payload->>'correction_date')::date
    OR coalesce(length(trim(req.payload->>'evidence_reference')),0)=0
    OR coalesce(length(trim(req.payload->>'reason')),0)=0
    OR jsonb_typeof(req.payload::jsonb#>'{changes,profiles}') IS DISTINCT FROM 'array'
    OR jsonb_typeof(req.payload::jsonb#>'{changes,rules}') IS DISTINCT FROM 'array'
    OR (jsonb_array_length(req.payload::jsonb#>'{changes,profiles}')+jsonb_array_length(req.payload::jsonb#>'{changes,rules}')=0
      AND req.payload::jsonb->'recalculation_basis' IS NULL) THEN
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
        AND ((snap->>'schema'='payroll-tax-policy-source-v1' AND s.psp_legacy_accepted
          AND NOT (item#>'{statutory,header}') ? 'psp_legacy_accepted'
          AND (to_jsonb(s)-'psp_legacy_accepted')=(to_jsonb(jsonb_populate_record(NULL::payroll_statutory_results,item#>'{statutory,header}'))-'psp_legacy_accepted'))
        OR (snap->>'schema'='payroll-tax-policy-source-v2' AND (item#>'{statutory,header}') ? 'psp_legacy_accepted'
          AND to_jsonb(s)=to_jsonb(jsonb_populate_record(NULL::payroll_statutory_results,item#>'{statutory,header}'))))) THEN
      RAISE EXCEPTION 'Tax-policy original income or statutory evidence differs from frozen source' USING ERRCODE='23514';
    END IF;
    IF jsonb_typeof(item#>'{statutory,lines}') IS DISTINCT FROM 'array'
      OR jsonb_array_length(item#>'{statutory,lines}')<>(SELECT count(DISTINCT value->>'id') FROM jsonb_array_elements(item#>'{statutory,lines}'))
      OR jsonb_array_length(item#>'{statutory,lines}')<>(SELECT count(*) FROM payroll_statutory_result_lines l WHERE l.company_id=c.company_id AND l.payroll_statutory_result_id=(item#>>'{statutory,header,id}')::integer)
      OR EXISTS (SELECT 1 FROM jsonb_array_elements(item#>'{statutory,lines}') e WHERE NOT EXISTS (SELECT 1 FROM payroll_statutory_result_lines l
        WHERE l.company_id=c.company_id AND l.payroll_statutory_result_id=(item#>>'{statutory,header,id}')::integer
        AND to_jsonb(l)=to_jsonb(jsonb_populate_record(NULL::payroll_statutory_result_lines,e))
        AND ((snap->>'schema'='payroll-tax-policy-source-v1' AND l.source_psp_decision_id IS NULL AND NOT e ? 'source_psp_decision_id')
          OR (snap->>'schema'='payroll-tax-policy-source-v2' AND e ? 'source_psp_decision_id')))) THEN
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
  IF snap->>'schema'='payroll-tax-policy-source-v2' THEN
    IF snap->'psp_claim_context' IS DISTINCT FROM erp_psp_claim_context(req.company_id,req.employee_id,p.start_date) THEN
      RAISE EXCEPTION 'Tax source v2 requires exact current independently reviewed PSP claim context' USING ERRCODE='23514'; END IF;
    FOR item IN SELECT value FROM jsonb_array_elements(snap->'calculations') LOOP
      IF NOT item ? 'psp_binding' OR NOT item ? 'psp_decision' THEN
        RAISE EXCEPTION 'Tax source v2 cannot omit PSP binding/decision provenance' USING ERRCODE='23514'; END IF;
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
END $$;""",
)

def upgrade():
    for statement in _FUNCTIONS:
        op.execute(statement)
    for table in ('payroll_tax_policy_correction_reviews', 'payroll_sick_correction_applications'):
        op.execute(f'CREATE CONSTRAINT TRIGGER psp_recalc_batch_complete AFTER INSERT ON {table} DEFERRABLE INITIALLY DEFERRED FOR EACH ROW EXECUTE FUNCTION erp_psp_recalc_batch_complete()')


def downgrade():
    op.execute('LOCK TABLE payroll_tax_policy_correction_requests,payroll_tax_policy_correction_reviews,payroll_sick_correction_applications,payroll_psp_claims,payroll_psp_claim_reviews,payroll_psp_monthly_decisions IN ACCESS EXCLUSIVE MODE')
    history = """SELECT EXISTS(SELECT 1 FROM payroll_tax_policy_correction_requests WHERE payload::jsonb ? 'recalculation_basis')
      OR EXISTS(SELECT 1 FROM payroll_psp_monthly_decisions WHERE source_snapshot#>>'{claim,schema}'='psp-approved-claim-context-v2')
      OR EXISTS(SELECT 1 FROM payroll_psp_claims c JOIN payroll_psp_claim_reviews r ON r.company_id=c.company_id AND r.claim_id=c.id AND r.decision='approved'
        WHERE c.event_kind='withdrawal' OR EXISTS(SELECT 1 FROM jsonb_array_elements(c.payload#>'{data,facts,grounds}') g
          WHERE g->>'began_on' IS NOT NULL AND EXISTS(SELECT 1 FROM payroll_psp_claims prior JOIN payroll_psp_claim_reviews pr
            ON pr.company_id=prior.company_id AND pr.claim_id=prior.id AND pr.decision='approved',
            jsonb_array_elements(prior.payload#>'{data,facts,events}') e
            WHERE prior.company_id=c.company_id AND prior.employee_id=c.employee_id AND e->>'kind'='status_lost'
              AND e->>'category'=g->>'category' AND (e->>'occurred_on')::date<(g->>'began_on')::date)))"""
    if op.get_bind().scalar(sa.text(history)):
        raise RuntimeError('Cannot discard retained PSP withdrawal, reacquisition or mandatory recalculation history')
    for table in ('payroll_tax_policy_correction_reviews', 'payroll_sick_correction_applications'):
        op.execute(f'DROP TRIGGER psp_recalc_batch_complete ON {table}')
    for statement in _PREVIOUS_FUNCTIONS:
        op.execute(statement)
    for signature in ('erp_psp_recalc_batch_complete()', 'erp_psp_recalc_basis_check(payroll_tax_policy_correction_requests)',
                      'erp_psp_recalc_final_month(payroll_tax_policy_correction_requests,payroll_periods)',
                      'erp_psp_withdrawal_month(payroll_psp_claims,boolean)'):
        op.execute('DROP FUNCTION '+signature)

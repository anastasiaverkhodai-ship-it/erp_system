"""Add documentary guards for child-related PSP, preserving previous records.

Only existing functions are replaced. No DML, privilege grants or time-based
defaults. The preimages are retained locally for an exact reversible migration.
"""
from alembic import op

revision = 'p13pspmed261212'
down_revision = 'p13emprec261208'
branch_labels = None
depends_on = None

_BEFORE = (
    r"""CREATE OR REPLACE FUNCTION erp_psp_document_check(d payroll_psp_documents) RETURNS void LANGUAGE plpgsql AS $$
DECLARE e payroll_employee_tax_evidence%ROWTYPE;
BEGIN
  IF d.document_kind NOT IN ('application','birth_or_parentage_or_foreign_age','guardianship_order','passport',
    'marriage_certificate','spouse_death_certificate','child_under16_moh_conclusion','child_pension_certificate','child16_18_msec',
    'chornobyl_qualified_certificate_or_award','study_and_no_budget_scholarship_certificate','adult_disability_pension_certificate',
    'adult_msec','expert_team_extract_unverified_psp_admissibility','president_human_rights_scholarship_act',
    'competent_combat_certificate','qualified_award_book_or_competent_certificate','wwii_rear_work_certificate',
    'competent_persecution_or_rehabilitation_certificate','nazi_persecution_victim_certificate',
    'competent_forced_removal_certificate','competent_blockade_presence_certificate','psp_actual_withholding','psp_collection_authority','psp_employer_coverage','psp_employer_repayment','psp_personal_repayment','psp_annual_declaration','psp_recovery_reversal') THEN
    RAISE EXCEPTION 'Unknown native PSP document classification' USING ERRCODE='23514';
  END IF;
  IF d.source_kind='uploaded_copy' THEN
    IF d.content_bytes IS NULL OR octet_length(d.content_bytes) NOT BETWEEN 1 AND 8388608
      OR d.content_size IS DISTINCT FROM octet_length(d.content_bytes)
      OR d.content_sha256 IS DISTINCT FROM encode(sha256(d.content_bytes),'hex')
      OR d.content_media_type IS NULL OR d.content_media_type NOT IN ('application/pdf','image/png','image/jpeg','text/plain') THEN
      RAISE EXCEPTION 'PSP uploaded content requires exact bytes, size, hash and allowed media type' USING ERRCODE='23514';
    END IF;
    IF (d.content_media_type='application/pdf' AND substring(d.content_bytes from 1 for 5)<>decode('255044462d','hex'))
      OR (d.content_media_type='image/png' AND substring(d.content_bytes from 1 for 8)<>decode('89504e470d0a1a0a','hex'))
      OR (d.content_media_type='image/jpeg' AND substring(d.content_bytes from 1 for 3)<>decode('ffd8ff','hex'))
      OR (d.content_media_type='text/plain' AND convert_from(d.content_bytes,'UTF8') !~ '[^[:space:]]') THEN
      RAISE EXCEPTION 'PSP content does not match the declared document format' USING ERRCODE='23514';
    END IF;
  ELSIF d.source_kind='paper_archive' THEN
    IF d.archive_reference IS NULL OR length(trim(d.archive_reference))<8 THEN
      RAISE EXCEPTION 'PSP paper evidence requires its actual archive reference' USING ERRCODE='23514';
    END IF;
  ELSIF d.source_kind='existing_tax_evidence' THEN
    SELECT * INTO e FROM payroll_employee_tax_evidence WHERE company_id=d.company_id AND employee_id=d.employee_id AND id=d.existing_tax_evidence_id;
    IF e.id IS NULL OR e.verification_status<>'verified' OR e.verified_by IS NULL OR e.verified_at IS NULL OR e.verified_by=e.created_by
      OR (e.issued_on,e.valid_from,e.valid_to,e.document_number) IS DISTINCT FROM (d.issued_on,d.valid_from,d.valid_to,d.document_number)
      OR to_jsonb(e) IS DISTINCT FROM to_jsonb(jsonb_populate_record(NULL::payroll_employee_tax_evidence,d.source_evidence_snapshot)) THEN
      RAISE EXCEPTION 'PSP linked generic evidence must preserve exact independently verified native facts' USING ERRCODE='23514';
    END IF;
  ELSE RAISE EXCEPTION 'Unknown PSP document source' USING ERRCODE='23514'; END IF;
  IF erp_psp_digest(erp_psp_document_body(d)) IS DISTINCT FROM d.fingerprint THEN
    RAISE EXCEPTION 'PSP document metadata fingerprint does not match actual evidence' USING ERRCODE='23514';
  END IF;
END $$;""",
    r"""CREATE OR REPLACE FUNCTION erp_psp_facts_check(c payroll_psp_claims) RETURNS void LANGUAGE plpgsql AS $$
DECLARE facts jsonb:=c.payload#>'{data,facts}'; item jsonb; doc payroll_psp_documents%ROWTYPE; application payroll_psp_documents%ROWTYPE;
BEGIN
  IF jsonb_typeof(facts->'employer_elected') IS DISTINCT FROM 'boolean'
    OR jsonb_typeof(facts->'threshold_multiplier_elected') IS DISTINCT FROM 'boolean'
    OR jsonb_typeof(facts->'prohibited_simultaneous_budget_income') IS DISTINCT FROM 'boolean'
    OR jsonb_typeof(facts->'other_parent_not_using_multiplier') NOT IN ('boolean','null')
    OR jsonb_array_length(facts->'grounds')<>(SELECT count(DISTINCT value->>'category') FROM jsonb_array_elements(facts->'grounds'))
    OR jsonb_array_length(facts->'children')<>(SELECT count(DISTINCT value->>'key') FROM jsonb_array_elements(facts->'children')) THEN
    RAISE EXCEPTION 'PSP factual booleans or distinct category/child membership required' USING ERRCODE='23514'; END IF;
  SELECT * INTO application FROM payroll_psp_documents WHERE company_id=c.company_id AND employee_id=c.employee_id AND id=(facts->>'application_document_id')::integer;
  IF application.id IS NULL OR application.document_kind<>'application' OR application.subject_key<>'employee'
    OR (c.event_kind IN ('application','change') AND application.received_on<>c.received_on) THEN
    RAISE EXCEPTION 'PSP application and actual receipt do not match' USING ERRCODE='23514'; END IF;
  FOR doc IN SELECT d.* FROM payroll_psp_documents d JOIN jsonb_array_elements(c.payload#>'{document_manifest,documents}') x ON d.id=(x->>'id')::integer AND d.company_id=c.company_id LOOP
    IF doc.received_on>c.received_on THEN RAISE EXCEPTION 'Claim cannot precede receipt of its documents' USING ERRCODE='23514'; END IF;
  END LOOP;
  FOR item IN SELECT value FROM jsonb_array_elements(facts->'grounds') LOOP
    IF NOT erp_psp_keys(item,ARRAY['category','status','document_ids','child_keys','began_on','not_in_registered_marriage'])
      OR item->>'category' IS NULL OR item->>'category' NOT IN ('base','children_two_plus','single_parent_child','disabled_child','chornobyl_1_2','student_no_budget_stipend','disability_i_ii','lifelong_human_rights_scholar','combat_abroad','highest_awards','wwii_or_disabled_combat_abroad','nazi_persecution_or_rehabilitated','forced_removal','leningrad_blockade')
      OR jsonb_typeof(item->'document_ids') IS DISTINCT FROM 'array' OR jsonb_typeof(item->'child_keys') IS DISTINCT FROM 'array'
      OR jsonb_typeof(item->'not_in_registered_marriage') NOT IN ('boolean','null') THEN
      RAISE EXCEPTION 'PSP ground must follow typed category/document facts' USING ERRCODE='23514'; END IF;
    PERFORM erp_psp_document_set(c.company_id,c.employee_id,item->'document_ids','employee',c.received_on,'[]');
  END LOOP;
  FOR item IN SELECT value FROM jsonb_array_elements(facts->'children') LOOP
    IF NOT erp_psp_keys(item,ARRAY['key','born_on','relationship','was_maintained_in_eligible_period','disabled_during_eligible_period','document_ids'])
      OR coalesce(length(trim(item->>'key')),0)=0 OR (item->>'born_on')::date IS NULL
      OR item->>'relationship' IS NULL OR item->>'relationship' NOT IN ('parent','guardian','trustee')
      OR jsonb_typeof(item->'was_maintained_in_eligible_period') IS DISTINCT FROM 'boolean'
      OR jsonb_typeof(item->'disabled_during_eligible_period') IS DISTINCT FROM 'boolean'
      OR jsonb_typeof(item->'document_ids') IS DISTINCT FROM 'array' OR jsonb_array_length(item->'document_ids')=0 THEN
      RAISE EXCEPTION 'PSP child requires complete typed facts and documents' USING ERRCODE='23514'; END IF;
    PERFORM erp_psp_document_set(c.company_id,c.employee_id,item->'document_ids',item->>'key',c.received_on,'[]');
  END LOOP;
  FOR item IN SELECT value FROM jsonb_array_elements(facts->'events') LOOP
    IF NOT erp_psp_keys(item,ARRAY['kind','occurred_on','subject_key','category','document_ids'])
      OR item->>'kind' IS NULL OR item->>'kind' NOT IN ('child_death','parent_rights_lost','child_state_maintenance','child_cadet_state_maintenance','status_lost','remarriage','child_disability_ended','employment_termination','employee_death','residency_lost','verified_169_2_4_violation')
      OR (item->>'occurred_on')::date IS NULL OR coalesce(length(trim(item->>'subject_key')),0)=0
      OR jsonb_typeof(item->'document_ids') IS DISTINCT FROM 'array' OR jsonb_array_length(item->'document_ids')=0
      OR EXISTS (SELECT 1 FROM payroll_psp_documents d WHERE d.company_id=c.company_id AND item->'document_ids' @> jsonb_build_array(d.id)
        AND d.issued_on<(item->>'occurred_on')::date) THEN
      RAISE EXCEPTION 'PSP lifecycle event requires actual dated documentary proof' USING ERRCODE='23514'; END IF;
    PERFORM erp_psp_document_set(c.company_id,c.employee_id,item->'document_ids',item->>'subject_key',c.received_on,'[]');
  END LOOP;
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
)

_AFTER = (
    r"""CREATE OR REPLACE FUNCTION erp_psp_document_check(d payroll_psp_documents) RETURNS void LANGUAGE plpgsql AS $$
DECLARE e payroll_employee_tax_evidence%ROWTYPE;
BEGIN
  IF d.document_kind NOT IN ('application','birth_or_parentage_or_foreign_age','guardianship_order','passport',
    'marriage_certificate','spouse_death_certificate','child_under16_moh_conclusion','child_pension_certificate','child_relinquishment_evidence','child16_18_msec',
    'chornobyl_qualified_certificate_or_award','study_and_no_budget_scholarship_certificate','adult_disability_pension_certificate',
    'adult_msec','expert_team_extract_unverified_psp_admissibility','president_human_rights_scholarship_act',
    'competent_combat_certificate','qualified_award_book_or_competent_certificate','wwii_rear_work_certificate',
    'competent_persecution_or_rehabilitation_certificate','nazi_persecution_victim_certificate',
    'competent_forced_removal_certificate','competent_blockade_presence_certificate','psp_actual_withholding','psp_collection_authority','psp_employer_coverage','psp_employer_repayment','psp_personal_repayment','psp_annual_declaration','psp_recovery_reversal') THEN
    RAISE EXCEPTION 'Unknown native PSP document classification' USING ERRCODE='23514';
  END IF;
  IF d.source_kind='uploaded_copy' THEN
    IF d.content_bytes IS NULL OR octet_length(d.content_bytes) NOT BETWEEN 1 AND 8388608
      OR d.content_size IS DISTINCT FROM octet_length(d.content_bytes)
      OR d.content_sha256 IS DISTINCT FROM encode(sha256(d.content_bytes),'hex')
      OR d.content_media_type IS NULL OR d.content_media_type NOT IN ('application/pdf','image/png','image/jpeg','text/plain') THEN
      RAISE EXCEPTION 'PSP uploaded content requires exact bytes, size, hash and allowed media type' USING ERRCODE='23514';
    END IF;
    IF (d.content_media_type='application/pdf' AND substring(d.content_bytes from 1 for 5)<>decode('255044462d','hex'))
      OR (d.content_media_type='image/png' AND substring(d.content_bytes from 1 for 8)<>decode('89504e470d0a1a0a','hex'))
      OR (d.content_media_type='image/jpeg' AND substring(d.content_bytes from 1 for 3)<>decode('ffd8ff','hex'))
      OR (d.content_media_type='text/plain' AND convert_from(d.content_bytes,'UTF8') !~ '[^[:space:]]') THEN
      RAISE EXCEPTION 'PSP content does not match the declared document format' USING ERRCODE='23514';
    END IF;
  ELSIF d.source_kind='paper_archive' THEN
    IF d.archive_reference IS NULL OR length(trim(d.archive_reference))<8 THEN
      RAISE EXCEPTION 'PSP paper evidence requires its actual archive reference' USING ERRCODE='23514';
    END IF;
  ELSIF d.source_kind='existing_tax_evidence' THEN
    SELECT * INTO e FROM payroll_employee_tax_evidence WHERE company_id=d.company_id AND employee_id=d.employee_id AND id=d.existing_tax_evidence_id;
    IF e.id IS NULL OR e.verification_status<>'verified' OR e.verified_by IS NULL OR e.verified_at IS NULL OR e.verified_by=e.created_by
      OR (e.issued_on,e.valid_from,e.valid_to,e.document_number) IS DISTINCT FROM (d.issued_on,d.valid_from,d.valid_to,d.document_number)
      OR to_jsonb(e) IS DISTINCT FROM to_jsonb(jsonb_populate_record(NULL::payroll_employee_tax_evidence,d.source_evidence_snapshot)) THEN
      RAISE EXCEPTION 'PSP linked generic evidence must preserve exact independently verified native facts' USING ERRCODE='23514';
    END IF;
  ELSE RAISE EXCEPTION 'Unknown PSP document source' USING ERRCODE='23514'; END IF;
  IF erp_psp_digest(erp_psp_document_body(d)) IS DISTINCT FROM d.fingerprint THEN
    RAISE EXCEPTION 'PSP document metadata fingerprint does not match actual evidence' USING ERRCODE='23514';
  END IF;
END $$;""",
    r"""CREATE OR REPLACE FUNCTION erp_psp_facts_check(c payroll_psp_claims) RETURNS void LANGUAGE plpgsql AS $$
DECLARE facts jsonb:=c.payload#>'{data,facts}'; item jsonb; doc payroll_psp_documents%ROWTYPE; application payroll_psp_documents%ROWTYPE;
BEGIN
  IF jsonb_typeof(facts->'employer_elected') IS DISTINCT FROM 'boolean'
    OR jsonb_typeof(facts->'threshold_multiplier_elected') IS DISTINCT FROM 'boolean'
    OR jsonb_typeof(facts->'prohibited_simultaneous_budget_income') IS DISTINCT FROM 'boolean'
    OR jsonb_typeof(facts->'other_parent_not_using_multiplier') NOT IN ('boolean','null')
    OR jsonb_array_length(facts->'grounds')<>(SELECT count(DISTINCT value->>'category') FROM jsonb_array_elements(facts->'grounds'))
    OR jsonb_array_length(facts->'children')<>(SELECT count(DISTINCT value->>'key') FROM jsonb_array_elements(facts->'children')) THEN
    RAISE EXCEPTION 'PSP factual booleans or distinct category/child membership required' USING ERRCODE='23514'; END IF;
  SELECT * INTO application FROM payroll_psp_documents WHERE company_id=c.company_id AND employee_id=c.employee_id AND id=(facts->>'application_document_id')::integer;
  IF application.id IS NULL OR application.document_kind<>'application' OR application.subject_key<>'employee'
    OR (c.event_kind IN ('application','change') AND application.received_on<>c.received_on) THEN
    RAISE EXCEPTION 'PSP application and actual receipt do not match' USING ERRCODE='23514'; END IF;
  FOR doc IN SELECT d.* FROM payroll_psp_documents d JOIN jsonb_array_elements(c.payload#>'{document_manifest,documents}') x ON d.id=(x->>'id')::integer AND d.company_id=c.company_id LOOP
    IF doc.received_on>c.received_on THEN RAISE EXCEPTION 'Claim cannot precede receipt of its documents' USING ERRCODE='23514'; END IF;
  END LOOP;
  FOR item IN SELECT value FROM jsonb_array_elements(facts->'grounds') LOOP
    IF NOT erp_psp_keys(item,ARRAY['category','status','document_ids','child_keys','began_on','not_in_registered_marriage'])
      OR item->>'category' IS NULL OR item->>'category' NOT IN ('base','children_two_plus','single_parent_child','disabled_child','chornobyl_1_2','student_no_budget_stipend','disability_i_ii','lifelong_human_rights_scholar','combat_abroad','highest_awards','wwii_or_disabled_combat_abroad','nazi_persecution_or_rehabilitated','forced_removal','leningrad_blockade')
      OR jsonb_typeof(item->'document_ids') IS DISTINCT FROM 'array' OR jsonb_typeof(item->'child_keys') IS DISTINCT FROM 'array'
      OR jsonb_typeof(item->'not_in_registered_marriage') NOT IN ('boolean','null') THEN
      RAISE EXCEPTION 'PSP ground must follow typed category/document facts' USING ERRCODE='23514'; END IF;
    PERFORM erp_psp_document_set(c.company_id,c.employee_id,item->'document_ids','employee',c.received_on,'[]');
  END LOOP;
  FOR item IN SELECT value FROM jsonb_array_elements(facts->'children') LOOP
    IF NOT erp_psp_keys(item,ARRAY['key','born_on','relationship','was_maintained_in_eligible_period','disabled_during_eligible_period','document_ids'])
      OR coalesce(length(trim(item->>'key')),0)=0 OR (item->>'born_on')::date IS NULL
      OR item->>'relationship' IS NULL OR item->>'relationship' NOT IN ('parent','guardian','trustee')
      OR jsonb_typeof(item->'was_maintained_in_eligible_period') IS DISTINCT FROM 'boolean'
      OR jsonb_typeof(item->'disabled_during_eligible_period') IS DISTINCT FROM 'boolean'
      OR jsonb_typeof(item->'document_ids') IS DISTINCT FROM 'array' OR jsonb_array_length(item->'document_ids')=0 THEN
      RAISE EXCEPTION 'PSP child requires complete typed facts and documents' USING ERRCODE='23514'; END IF;
    PERFORM erp_psp_document_set(c.company_id,c.employee_id,item->'document_ids',item->>'key',c.received_on,'[]');
  END LOOP;
  FOR item IN SELECT value FROM jsonb_array_elements(facts->'events') LOOP
    IF NOT erp_psp_keys(item,ARRAY['kind','occurred_on','subject_key','category','document_ids'])
      OR item->>'kind' IS NULL OR item->>'kind' NOT IN ('child_death','parent_rights_lost','child_relinquished','child_state_maintenance','child_cadet_state_maintenance','status_lost','remarriage','child_disability_ended','employment_termination','employee_death','residency_lost','verified_169_2_4_violation')
      OR (item->>'occurred_on')::date IS NULL OR coalesce(length(trim(item->>'subject_key')),0)=0
      OR jsonb_typeof(item->'document_ids') IS DISTINCT FROM 'array' OR jsonb_array_length(item->'document_ids')=0
      OR EXISTS (SELECT 1 FROM payroll_psp_documents d WHERE d.company_id=c.company_id AND item->'document_ids' @> jsonb_build_array(d.id)
        AND d.issued_on<(item->>'occurred_on')::date) THEN
      RAISE EXCEPTION 'PSP lifecycle event requires actual dated documentary proof' USING ERRCODE='23514'; END IF;
    PERFORM erp_psp_document_set(c.company_id,c.employee_id,item->'document_ids',item->>'subject_key',c.received_on,'[]');
    IF item->>'kind'='child_relinquished' THEN
      IF item->'category' IS DISTINCT FROM 'null'::jsonb OR item->>'subject_key'='employee'
        OR NOT EXISTS (SELECT 1 FROM jsonb_array_elements(facts->'children') ch
          WHERE ch->>'key'=item->>'subject_key' AND ch->>'relationship'='parent'
          AND (ch->>'born_on')::date<=(item->>'occurred_on')::date) THEN
        RAISE EXCEPTION 'Child relinquishment requires identified parent and child' USING ERRCODE='23514';
      END IF;
      IF EXISTS (SELECT 1 FROM jsonb_array_elements(item->'document_ids') AS linked(id)
        WHERE jsonb_typeof(linked.id)<>'number' OR NOT EXISTS (
          SELECT 1 FROM payroll_psp_documents d WHERE d.company_id=c.company_id AND d.employee_id=c.employee_id
            AND d.subject_key=item->>'subject_key' AND to_jsonb(d.id)=linked.id
            AND d.document_kind='child_relinquishment_evidence' AND d.source_kind IN ('uploaded_copy','paper_archive')
            AND coalesce(d.document_number,'') ~ '[^[:space:]]'
            AND d.valid_from=(item->>'occurred_on')::date AND d.issued_on>=(item->>'occurred_on')::date
            AND d.received_on<=c.received_on)) THEN
        RAISE EXCEPTION 'Child relinquishment requires dated native proof' USING ERRCODE='23514';
      END IF;
    END IF;
  END LOOP;
END $$;""",
    r"""CREATE OR REPLACE FUNCTION erp_psp_ground(co integer, emp integer, facts jsonb, ground jsonb, month_day date, wage numeric)
RETURNS jsonb LANGUAGE plpgsql AS $$
DECLARE category text:=ground->>'category'; end_day date:=(month_day+interval '1 month - 1 day')::date;
  regained boolean:=false; source_docs jsonb:=ground->'document_ids';
  early_proof text; late_proof text; transition boolean;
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
          OR e->>'kind' IN ('parent_rights_lost','child_relinquished','child_state_maintenance','child_cadet_state_maintenance'))) THEN CONTINUE; END IF;
      IF category='disabled_child' AND EXISTS (SELECT 1 FROM jsonb_array_elements(facts->'events') e
        WHERE e->>'subject_key'=child_key AND e->>'kind'='child_disability_ended' AND date_trunc('month',(e->>'occurred_on')::date)<=month_day) THEN
        RAISE EXCEPTION 'Unclassified child disability end month' USING ERRCODE='23514';
      END IF;
      requirements:='[["birth_or_parentage_or_foreign_age"]]';
      IF relation IN ('guardian','trustee') THEN requirements:=requirements||'[["guardianship_order"]]'::jsonb; END IF;
      transition:=false;
      IF category='disabled_child' THEN
        birthday16:=((child->>'born_on')::date+interval '16 years')::date;
        transition:=date_trunc('month',birthday16)=month_day AND extract(day FROM birthday16)<>1;
        IF NOT transition THEN
          requirements:=requirements||CASE WHEN end_day<birthday16 THEN '[["child_under16_moh_conclusion"]]'::jsonb
            ELSE '[["child_pension_certificate","child16_18_msec"]]'::jsonb END;
        END IF;
      END IF;
      birthday18:=((child->>'born_on')::date+interval '18 years')::date;
      doc_ids:=erp_psp_document_set(co,emp,child->'document_ids',child_key,end_day,requirements,false,birthday18);
      IF transition THEN
        SELECT d.id::text INTO early_proof FROM payroll_psp_documents d
          WHERE d.company_id=co AND d.employee_id=emp AND d.subject_key=child_key
            AND child->'document_ids' @> jsonb_build_array(d.id)
            AND d.document_kind='child_under16_moh_conclusion' AND d.received_on<=month_day
            AND d.valid_from<=month_day AND d.valid_to>=birthday16
          ORDER BY d.received_on,d.id::text COLLATE "C" LIMIT 1;
        SELECT d.id::text INTO late_proof FROM payroll_psp_documents d
          WHERE d.company_id=co AND d.employee_id=emp AND d.subject_key=child_key
            AND child->'document_ids' @> jsonb_build_array(d.id)
            AND d.document_kind='child_pension_certificate' AND d.received_on<=birthday16
            AND d.valid_from<=birthday16 AND d.valid_to>=end_day
          ORDER BY d.received_on,d.id::text COLLATE "C" LIMIT 1;
        IF early_proof IS NULL OR late_proof IS NULL THEN
          RAISE EXCEPTION 'Unverified midmonth child medical transition' USING ERRCODE='23514';
        END IF;
        doc_ids:=doc_ids||jsonb_build_array(early_proof,late_proof);
      END IF;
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
)

_HISTORY_GUARD = r"""
DO $$ BEGIN
  IF EXISTS (SELECT 1 FROM payroll_psp_documents WHERE document_kind='child_relinquishment_evidence')
    OR EXISTS (
      WITH used_claims AS (
        SELECT company_id,claim_id,review_month AS income_month
        FROM payroll_psp_claim_reviews WHERE decision='approved'
        UNION ALL
        SELECT company_id,(source_snapshot#>>'{claim,entitlement_claim_id}')::integer,income_month
        FROM payroll_psp_monthly_decisions
      )
      SELECT 1 FROM used_claims used
        JOIN payroll_psp_claims c ON c.company_id=used.company_id AND c.id=used.claim_id
        CROSS JOIN LATERAL jsonb_array_elements(c.payload#>'{data,facts,children}') ch
        CROSS JOIN LATERAL jsonb_array_elements(c.payload#>'{data,facts,grounds}') g
      WHERE g->>'category'='disabled_child' AND (ch->>'disabled_during_eligible_period')::boolean
        AND (g->'child_keys'='[]'::jsonb OR g->'child_keys' @> jsonb_build_array(ch->>'key'))
        AND date_trunc('month',(ch->>'born_on')::date+interval '16 years')=used.income_month
        AND extract(day FROM (ch->>'born_on')::date)<>1
        AND EXISTS (SELECT 1 FROM payroll_psp_documents d WHERE d.company_id=c.company_id
          AND d.employee_id=c.employee_id AND d.subject_key=ch->>'key'
          AND ch->'document_ids' @> jsonb_build_array(d.id)
          AND d.document_kind='child_under16_moh_conclusion')
        AND EXISTS (SELECT 1 FROM payroll_psp_documents d WHERE d.company_id=c.company_id
          AND d.employee_id=c.employee_id AND d.subject_key=ch->>'key'
          AND ch->'document_ids' @> jsonb_build_array(d.id)
          AND d.document_kind='child_pension_certificate')
    ) THEN
    RAISE EXCEPTION 'Cannot remove retained PSP child evidence history' USING ERRCODE='23514';
  END IF;
END $$;
"""


def upgrade():
    for statement in _AFTER:
        op.execute(statement)


def downgrade():
    op.execute('LOCK TABLE payroll_psp_documents, payroll_psp_claims, payroll_psp_claim_reviews, '
               'payroll_psp_monthly_decisions IN ACCESS EXCLUSIVE MODE')
    op.execute(_HISTORY_GUARD)
    for statement in _BEFORE:
        op.execute(statement)

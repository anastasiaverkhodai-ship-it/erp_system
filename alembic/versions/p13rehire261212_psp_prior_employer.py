"""One PSP per employee/month across actual changes of employer, DPS ZIR 27413."""
from alembic import op

revision = 'p13rehire261212'
down_revision = 'p13annual261212'
branch_labels = None
depends_on = None

_BEFORE = (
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
    r"""CREATE OR REPLACE FUNCTION erp_psp_entitlement(co integer, emp integer, facts jsonb, month_day date, wage numeric, income_ids jsonb)
RETURNS jsonb LANGUAGE plpgsql AS $$
DECLARE restored payroll_psp_restoration_proofs%ROWTYPE; end_day date:=(month_day+interval '1 month - 1 day')::date; reason text; chosen jsonb; candidates jsonb:='[]';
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
        IF facts->'_restoration' IS NULL THEN reason:='RIGHT_SUSPENDED_BY_169_2_4';EXIT;END IF;
        SELECT * INTO restored FROM payroll_psp_restoration_proofs WHERE company_id=co AND employee_id=emp AND id=(facts#>>'{_restoration,id}')::integer;
        IF restored.id IS NULL OR restored.source_sha256 IS DISTINCT FROM facts#>>'{_restoration,source_sha256}' OR restored.fully_repaid_on<(event->>'occurred_on')::date
          OR restored.eligible_from>month_day OR restored.source_snapshot->'violation_ids' IS DISTINCT FROM facts#>'{_restoration,violation_ids}' THEN RAISE EXCEPTION 'Invalid actual full repayment proof' USING ERRCODE='23514';END IF;
        PERFORM erp_pspr_restoration_check(restored,end_day);
      END IF;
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
END $$;
""",
)

_AFTER = (
    r"""CREATE OR REPLACE FUNCTION erp_psp_document_check(d payroll_psp_documents) RETURNS void LANGUAGE plpgsql AS $$
DECLARE e payroll_employee_tax_evidence%ROWTYPE;
BEGIN
  IF d.document_kind NOT IN ('application','birth_or_parentage_or_foreign_age','guardianship_order','passport',
    'marriage_certificate','spouse_death_certificate','child_under16_moh_conclusion','child_pension_certificate','child_relinquishment_evidence','previous_employer_psp_at_dismissal','child16_18_msec',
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
DECLARE facts jsonb:=c.payload#>'{data,facts}'; item jsonb; prior_psp jsonb; old_end date; new_start date; doc payroll_psp_documents%ROWTYPE; application payroll_psp_documents%ROWTYPE;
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
    IF NOT erp_psp_keys(item-'previous_psp',ARRAY['kind','occurred_on','subject_key','category','document_ids'])
      OR (item ? 'previous_psp') IS DISTINCT FROM (item->>'kind'='previous_employer_psp_applied')
      OR item->>'kind' IS NULL OR item->>'kind' NOT IN ('previous_employer_psp_applied','child_death','parent_rights_lost','child_relinquished','child_state_maintenance','child_cadet_state_maintenance','status_lost','remarriage','child_disability_ended','employment_termination','employee_death','residency_lost','verified_169_2_4_violation')
      OR (item->>'occurred_on')::date IS NULL OR coalesce(length(trim(item->>'subject_key')),0)=0
      OR jsonb_typeof(item->'document_ids') IS DISTINCT FROM 'array' OR jsonb_array_length(item->'document_ids')=0
      OR EXISTS (SELECT 1 FROM payroll_psp_documents d WHERE d.company_id=c.company_id AND item->'document_ids' @> jsonb_build_array(d.id)
        AND d.issued_on<(item->>'occurred_on')::date) THEN
      RAISE EXCEPTION 'PSP lifecycle event requires actual dated documentary proof' USING ERRCODE='23514'; END IF;
    PERFORM erp_psp_document_set(c.company_id,c.employee_id,item->'document_ids',item->>'subject_key',c.received_on,'[]');
    IF item->>'kind'='previous_employer_psp_applied' THEN
      prior_psp:=item->'previous_psp';
      IF jsonb_typeof(prior_psp) IS DISTINCT FROM 'object'
         OR NOT erp_psp_keys(prior_psp,ARRAY['income_month','amount_applied','new_employer_key','new_contract_id','new_start_date'])
         OR item->'category' IS DISTINCT FROM 'null'::jsonb
         OR coalesce(item->>'subject_key','') !~ '^UA:[0-9]{8}$'
         OR coalesce(prior_psp->>'new_employer_key','') !~ '^UA:[0-9]{8}$'
         OR item->>'subject_key'=prior_psp->>'new_employer_key'
         OR EXISTS (SELECT 1 FROM jsonb_array_elements(facts->'children') ch WHERE ch->>'key'=item->>'subject_key')
         OR NOT EXISTS (SELECT 1 FROM companies own WHERE own.id=c.company_id
                        AND 'UA:'||own.edrpou=prior_psp->>'new_employer_key')
         OR jsonb_typeof(prior_psp->'new_contract_id') IS DISTINCT FROM 'number'
         OR jsonb_typeof(prior_psp->'amount_applied') IS DISTINCT FROM 'string'
         OR (prior_psp->>'amount_applied')::numeric NOT BETWEEN 0.01 AND 9999999999999999.99
         OR round((prior_psp->>'amount_applied')::numeric,2)<>(prior_psp->>'amount_applied')::numeric THEN
        RAISE EXCEPTION 'Verified prior PSP amount and two distinct employer identities required' USING ERRCODE='23514';
      END IF;
      old_end:=(item->>'occurred_on')::date;
      new_start:=(prior_psp->>'new_start_date')::date;
      IF item->'occurred_on' IS DISTINCT FROM to_jsonb(old_end)
         OR new_start IS NULL OR prior_psp->'new_start_date' IS DISTINCT FROM to_jsonb(new_start)
         OR prior_psp->'income_month' IS DISTINCT FROM to_jsonb(date_trunc('month',old_end)::date)
         OR date_trunc('month',new_start)<>date_trunc('month',old_end)
         OR old_end>=new_start OR application.received_on<new_start
         OR NOT EXISTS (SELECT 1 FROM employment_contracts ctr
           WHERE ctr.company_id=c.company_id AND ctr.employee_id=c.employee_id AND ctr.status<>'cancelled'
             AND to_jsonb(ctr.id)=prior_psp->'new_contract_id' AND ctr.start_date=new_start)
         OR EXISTS (SELECT 1 FROM employment_contracts ctr
           WHERE ctr.company_id=c.company_id AND ctr.employee_id=c.employee_id AND ctr.status<>'cancelled'
             AND ctr.start_date<new_start AND (ctr.end_date IS NULL OR ctr.end_date>=new_start)) THEN
        RAISE EXCEPTION 'Prior PSP must match the dismissal month and actual later new employment' USING ERRCODE='23514';
      END IF;
      IF EXISTS (SELECT 1 FROM jsonb_array_elements(item->'document_ids') linked(id)
        WHERE jsonb_typeof(linked.id)<>'number' OR NOT EXISTS (
          SELECT 1 FROM payroll_psp_documents d WHERE d.company_id=c.company_id AND d.employee_id=c.employee_id
            AND d.subject_key=item->>'subject_key' AND to_jsonb(d.id)=linked.id
            AND d.document_kind='previous_employer_psp_at_dismissal' AND d.source_kind IN ('uploaded_copy','paper_archive')
            AND d.issued_on>=old_end AND d.received_on<=c.received_on)) THEN
        RAISE EXCEPTION 'Actual dated prior employer PSP evidence required' USING ERRCODE='23514';
      END IF;
    END IF;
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
    r"""CREATE OR REPLACE FUNCTION erp_psp_entitlement(co integer, emp integer, facts jsonb, month_day date, wage numeric, income_ids jsonb)
RETURNS jsonb LANGUAGE plpgsql AS $$
DECLARE restored payroll_psp_restoration_proofs%ROWTYPE; end_day date:=(month_day+interval '1 month - 1 day')::date; reason text; chosen jsonb; candidates jsonb:='[]';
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
        IF facts->'_restoration' IS NULL THEN reason:='RIGHT_SUSPENDED_BY_169_2_4';EXIT;END IF;
        SELECT * INTO restored FROM payroll_psp_restoration_proofs WHERE company_id=co AND employee_id=emp AND id=(facts#>>'{_restoration,id}')::integer;
        IF restored.id IS NULL OR restored.source_sha256 IS DISTINCT FROM facts#>>'{_restoration,source_sha256}' OR restored.fully_repaid_on<(event->>'occurred_on')::date
          OR restored.eligible_from>month_day OR restored.source_snapshot->'violation_ids' IS DISTINCT FROM facts#>'{_restoration,violation_ids}' THEN RAISE EXCEPTION 'Invalid actual full repayment proof' USING ERRCODE='23514';END IF;
        PERFORM erp_pspr_restoration_check(restored,end_day);
      END IF;
    END LOOP;
    END IF;
    IF reason IS NULL AND EXISTS (SELECT 1 FROM jsonb_array_elements(facts->'events') ev
      WHERE ev->>'kind'='previous_employer_psp_applied' AND date_trunc('month',(ev->>'occurred_on')::date)=month_day) THEN
      reason:='PSP_ALREADY_APPLIED_BY_PREVIOUS_EMPLOYER';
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
END $$;
""",
)

def upgrade():
    for statement in _AFTER:
        op.execute(statement)


def downgrade():
    op.execute('LOCK TABLE payroll_psp_documents IN ACCESS EXCLUSIVE MODE')
    op.execute("""DO $$ BEGIN
      IF EXISTS (SELECT 1 FROM payroll_psp_documents WHERE document_kind='previous_employer_psp_at_dismissal') THEN
        RAISE EXCEPTION 'Cannot remove prior employer PSP documentary history' USING ERRCODE='23514';
      END IF;
    END $$;""")
    for statement in _BEFORE:
        op.execute(statement)

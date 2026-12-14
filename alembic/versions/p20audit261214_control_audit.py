"""Capture committed ERP actions without copying sensitive source values."""
from alembic import op
import sqlalchemy as sa


revision = "p20audit261214"
down_revision = "p18fx261214"
branch_labels = None
depends_on = None

# Frozen at p18fx261214, including the migration-only payroll evidence tables.
# Neither the Alembic cursor nor the private FX concurrency fence is a business event.
_TABLES = """
accounting_periods accounting_rule_lines accounting_rules accounts attendance_records audit_logs
bank_accounts bank_statement_lines bank_statement_reconciliation_active_links
bank_statement_reconciliations bank_statements budget_plans cash_desk_opening_evidence
cash_desk_opening_reviews cash_desks cash_documents companies company_vat_policies contracts
counterparties counterparty_open_items counterparty_vat_registrations
customer_advance_clearing_events departments document_lines documents employee_salary_rates
employees employment_contracts employment_events employment_schedule_assignments
fixed_asset_acquisition_costs fixed_asset_card_history fixed_asset_commissionings
fixed_asset_depreciations fixed_asset_disposals fixed_asset_groups fixed_asset_locations
fixed_asset_opening_balances fixed_asset_repair_improvements fixed_asset_responsible_persons
fixed_asset_revaluation_impairments fixed_assets fx_events hr_changes idempotency_records
idempotency_results input_vat_credit_claims input_vat_fulfillment_bridge_events
inventory_cost_entries inventory_count_events inventory_count_variance_events
invoice_fulfillment_allocations journal_entries journal_entry_lines leave_requests
management_centers management_reports moving_average_balances moving_average_movements
opening_balance_details opening_balances order_vat_advance_lines order_vat_advance_transfers
order_vat_advances outbox_delivery_attempts outbox_events payment_settlement_allocations payments
payroll_advance_tax_remittances payroll_advances payroll_annex_archives
payroll_attendance_correction_requests payroll_attendance_corrections payroll_bank_batch_allocations
payroll_bank_batches payroll_calculation_lines payroll_calculation_psp_bindings
payroll_calculation_tax_policy_bindings payroll_calculations payroll_cash_documents
payroll_corrections payroll_d5_professional_evidence payroll_d6_evidence payroll_d6_evidence_reviews
payroll_dated_statutory_seals payroll_deduction_assessment_closures payroll_deduction_assessments
payroll_deduction_beneficiaries payroll_deduction_instructions payroll_deduction_legal_evidence
payroll_deduction_remainder_events payroll_deduction_remainders payroll_deduction_remittance_events
payroll_deduction_remittance_plans payroll_deduction_result_lines payroll_deduction_results
payroll_deduction_rule_approval_events payroll_deduction_rule_approvals payroll_disbursements
payroll_earnings_history payroll_employee_tax_evidence payroll_employee_tax_profiles
payroll_employment_expansion_requests payroll_employment_expansion_reviews
payroll_external_receipt_registry payroll_hr_review_snapshots payroll_income_classification_requests
payroll_income_classification_reviews payroll_income_date_approvals payroll_income_date_requests
payroll_input_salary_slices payroll_inputs payroll_insurance_evidence payroll_insurance_funding
payroll_insurance_funding_lines payroll_leave_accounts payroll_leave_accruals
payroll_leave_balance_entries payroll_leave_compensation_extra_sources
payroll_leave_compensation_lines payroll_leave_compensation_reversals payroll_leave_compensations
payroll_leave_correction_requests payroll_leave_corrections payroll_leave_day_corrections
payroll_leave_openings payroll_leave_transfers payroll_mapping_review_events
payroll_minimum_wage_correction_requests payroll_minimum_wage_correction_reviews
payroll_opening_debts payroll_opening_packages payroll_paid_income
payroll_payment_tax_allocation_candidate_events payroll_payment_tax_allocation_candidates
payroll_payment_tax_allocation_corrections payroll_payment_tax_document_integrity
payroll_payment_tax_document_reviews payroll_payment_tax_evidence payroll_payment_tax_secure_custody
payroll_payslip_lines payroll_payslips payroll_periods payroll_personnel_reporting_fact_reviews
payroll_personnel_reporting_facts payroll_product_review_events payroll_psp_claim_reviews
payroll_psp_claims payroll_psp_documents payroll_psp_monthly_decisions payroll_psp_recovery_cases
payroll_psp_recovery_events payroll_psp_recovery_evidence payroll_psp_recovery_reviews
payroll_psp_restoration_proofs payroll_recipient_remittance_lines payroll_recipient_remittances
payroll_regulatory_aggregate_snapshots payroll_regulatory_artifacts
payroll_regulatory_correction_snapshots payroll_regulatory_internal_snapshots
payroll_regulatory_report_rows payroll_regulatory_reports payroll_review_profile_changes
payroll_severance_adjustment_journals payroll_severance_correction_cases
payroll_severance_financial_proposals payroll_severance_independent_reviews
payroll_severance_statutory_snapshots payroll_short_insurance_earnings
payroll_sick_correction_applications payroll_sick_corrections payroll_sick_leave_calculation_sources
payroll_sick_leave_calculations payroll_sick_payroll_revisions payroll_sick_returns
payroll_statutory_base_rules payroll_statutory_line_sources payroll_statutory_rates
payroll_statutory_result_lines payroll_statutory_results payroll_supplements
payroll_tax_policy_correction_requests payroll_tax_policy_correction_reviews payroll_tax_remittance
payroll_tax_remittance_lines payroll_taxpayer_identity_reviews payroll_termination_severances
payroll_vacation_calculation_sources payroll_vacation_calculations payroll_withholding_batches
payroll_withholding_lines permissions positions price_types product_prices
product_tax_classifications products profit_tax_drafts profit_tax_postings profit_tax_profiles
purchase_landed_cost_allocation_events purchase_landed_cost_capitalizations
purchase_landed_cost_events purchase_landed_cost_valuation_events purchase_quotes
purchase_return_input_vat_credit_correction_events purchase_return_recognition_events
purchase_return_vat_adjustment_events purchase_value_correction_allocation_events
purchase_value_correction_fifo_impact_events
purchase_value_correction_input_vat_credit_correction_events
purchase_value_correction_ma_replay_events purchase_value_correction_vat_adjustment_events
recalculation_requests reservation_movements role_permissions roles sales_recognition_events
sales_return_cost_restoration_events sales_return_cost_restoration_fifo_slices
sales_return_recognition_events stock_balances stock_ledger stock_lot_consumptions stock_lots
supplier_advance_clearing_events tax_calculations tax_credit_evidence tax_invoice_correction_lines
tax_invoice_correction_registration_events tax_invoice_corrections tax_invoice_credit_evidence_links
tax_invoice_lines tax_invoice_registration_events tax_invoices tax_recognition_events
trade_document_lines trade_documents trade_fulfillment_lines trade_fulfillments trade_return_events
trade_value_correction_events treasury_events user_companies user_company_roles user_roles users
vat_advance_bridge_events vat_declaration_carry_forward_lines vat_declaration_export_artifacts
vat_declaration_source_lines vat_declaration_status_events vat_declarations
warehouse_transfer_events warehouse_transfer_lines warehouse_transfer_valuation_layers warehouses
work_schedule_days work_schedules year_end_closings
""".split()


_SCOPES = """
CREATE FUNCTION erp_audit_scopes(src text, item jsonb) RETURNS integer[]
LANGUAGE plpgsql SET search_path = pg_catalog, __SCHEMA__, pg_temp AS $$
DECLARE
    cid int;
    companies_affected int[];
BEGIN
    IF item IS NULL THEN RETURN ARRAY[]::int[]; END IF;
    IF src='companies' THEN
        cid := (item->>'id')::int;
    ELSIF item ? 'company_id' THEN
        cid := (item->>'company_id')::int;
    ELSIF src='document_lines' THEN
        SELECT company_id INTO cid FROM documents WHERE id=(item->>'document_id')::int;
        IF cid IS NULL THEN
            SELECT company_id INTO cid FROM products WHERE id=(item->>'product_id')::int;
        END IF;
    ELSIF src='journal_entry_lines' THEN
        SELECT company_id INTO cid FROM journal_entries WHERE id=(item->>'journal_entry_id')::int;
        IF cid IS NULL THEN
            SELECT company_id INTO cid FROM accounts WHERE id=(item->>'account_id')::int;
        END IF;
    ELSIF src='accounting_rule_lines' THEN
        SELECT company_id INTO cid FROM accounting_rules WHERE id=(item->>'accounting_rule_id')::int;
        IF cid IS NULL THEN
            SELECT company_id INTO cid FROM accounts WHERE id=(item->>'account_id')::int;
        END IF;
    ELSIF src='idempotency_results' THEN
        SELECT company_id INTO cid FROM idempotency_records WHERE id=(item->>'idempotency_record_id')::int;
    ELSIF src='outbox_delivery_attempts' THEN
        SELECT company_id INTO cid FROM outbox_events WHERE id=(item->>'outbox_event_id')::int;
    ELSIF src IN ('users','user_roles') THEN
        SELECT array_agg(DISTINCT company_id) INTO companies_affected FROM user_companies
         WHERE user_id=coalesce(item->>'user_id',item->>'id')::int;
    ELSIF src IN ('roles','role_permissions') THEN
        SELECT array_agg(DISTINCT company_id) INTO companies_affected FROM user_company_roles
         WHERE role_id=coalesce(item->>'role_id',item->>'id')::int;
    ELSIF src='permissions' THEN
        SELECT array_agg(DISTINCT a.company_id) INTO companies_affected FROM user_company_roles a
        JOIN role_permissions p ON p.role_id=a.role_id WHERE p.permission_id=(item->>'id')::int;
    END IF;
    -- Global changes remain global unless there is a concrete affected company.
    RETURN coalesce(companies_affected, ARRAY[cid]);
END $$;
"""


_CAPTURE = """
CREATE FUNCTION erp_control_audit() RETURNS trigger LANGUAGE plpgsql SECURITY DEFINER
SET search_path = pg_catalog, __SCHEMA__, pg_temp SET timezone = 'UTC' SET datestyle = 'ISO, YMD' AS $$
DECLARE
    actor int := nullif(current_setting('erp.actor_id', true),'')::int;
    prior jsonb;
    latest jsonb;
    old_scope int[];
    new_scope int[];
    cid int;
    old_item jsonb;
    new_item jsonb;
    item jsonb;
    ref text;
    names text[];
    omitted text[] := ARRAY['password_hash','password','secret','access_token','refresh_token','nonce',
                            'ciphertext','request_key','idempotency_key','token','key_id'];
BEGIN
    IF TG_OP='TRUNCATE' THEN
        -- A permitted bulk clear has no row triggers. Log one marker per affected tenant.
        EXECUTE format('INSERT INTO control_audit(company_id,actor_id,entity,operation,changed)
            SELECT DISTINCT unnest(erp_audit_scopes($1,to_jsonb(r))),$2,$1,''TRUNCATE'',ARRAY[]::text[]
            FROM %I.%I r', TG_TABLE_SCHEMA, TG_TABLE_NAME) USING TG_TABLE_NAME::text, actor;
        RETURN NULL;
    END IF;
    IF TG_OP<>'INSERT' THEN prior := to_jsonb(OLD); END IF;
    IF TG_OP<>'DELETE' THEN latest := to_jsonb(NEW); END IF;
    IF prior IS NOT DISTINCT FROM latest THEN RETURN NULL; END IF;
    old_scope := erp_audit_scopes(TG_TABLE_NAME::text,prior);
    new_scope := erp_audit_scopes(TG_TABLE_NAME::text,latest);
    FOR cid IN SELECT DISTINCT unnest(old_scope || new_scope) LOOP
        -- Scope each side separately, including a change of ownership.
        old_item := CASE WHEN array_position(old_scope,cid) IS NOT NULL THEN prior END;
        new_item := CASE WHEN array_position(new_scope,cid) IS NOT NULL THEN latest END;
        item := coalesce(new_item,old_item);
        ref := coalesce(item->>'id', nullif(concat_ws('/',item->>'user_id',item->>'company_id',
            item->>'role_id',item->>'permission_id',item->>'payroll_statutory_result_id'),''));
        SELECT array_agg(field ORDER BY field) INTO names
        FROM jsonb_object_keys(coalesce(old_item,'{}'::jsonb) || coalesce(new_item,'{}'::jsonb)) field
        WHERE old_item->field IS DISTINCT FROM new_item->field;
        INSERT INTO control_audit(company_id, actor_id, entity, entity_id, operation, changed, previous_hash, current_hash)
        VALUES (cid, actor, TG_TABLE_NAME, ref,
                CASE WHEN old_item IS NULL THEN 'INSERT' WHEN new_item IS NULL THEN 'DELETE' ELSE 'UPDATE' END,
                names, encode(sha256(convert_to((old_item - omitted)::text,'UTF8')),'hex'),
                       encode(sha256(convert_to((new_item - omitted)::text,'UTF8')),'hex'));
    END LOOP;
    RETURN NULL;
END $$;
"""


_ACCESS = """
CREATE FUNCTION erp_control_access(cid int, actor int, endpoint text, status int, action text, ref text)
RETURNS void LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, __SCHEMA__, pg_temp AS $$
BEGIN
    IF cid IS NULL OR actor IS NULL OR actor::text IS DISTINCT FROM current_setting('erp.actor_id',true)
        OR endpoint IS NULL OR length(endpoint)>255 OR endpoint !~ '^/api/v1/[a-zA-Z0-9_./{}:-]+$'
        OR status IS NULL OR action IS NULL OR NOT (
            (action IN ('VIEW','EXPORT') AND status BETWEEN 200 AND 299)
            OR (action='DENIED' AND status BETWEEN 400 AND 599))
        OR (ref IS NOT NULL AND ref !~ '^[1-9][0-9]{0,18}$')
        OR NOT EXISTS (
            SELECT 1 FROM user_companies uc JOIN users u ON u.id=uc.user_id AND u.is_active
            JOIN companies c ON c.id=uc.company_id AND c.is_active
            WHERE uc.company_id=cid AND uc.user_id=actor
        ) THEN
        RETURN;
    END IF;
    INSERT INTO control_audit(company_id,actor_id,entity,entity_id,operation,changed)
        VALUES (cid,actor,endpoint,ref,action,ARRAY['HTTP ' || status,
            CASE WHEN action='DENIED' THEN 'Відхилено запит ERP' ELSE 'Внутрішній облік ERP · доступ за роллю' END]);
END $$;
"""


def upgrade():
    db = op.get_bind()
    schema = db.dialect.identifier_preparer.quote_identifier(db.scalar(sa.text("SELECT current_schema()")))
    op.execute("""
        CREATE TABLE control_audit (
            id BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
            company_id INTEGER,
            actor_id INTEGER,
            entity VARCHAR(255) NOT NULL,
            entity_id TEXT,
            operation VARCHAR(8) NOT NULL CONSTRAINT ck_control_audit_operation
                CHECK (operation IN ('INSERT','UPDATE','DELETE','TRUNCATE','VIEW','EXPORT','DENIED')),
            changed TEXT[] NOT NULL,
            previous_hash VARCHAR(64),
            current_hash VARCHAR(64),
            transaction_id BIGINT NOT NULL DEFAULT txid_current(),
            created_at TIMESTAMPTZ NOT NULL DEFAULT statement_timestamp()
        )
    """)
    op.create_index("ix_control_audit_company_cursor", "control_audit", ["company_id", "id"])
    op.create_index("ix_control_audit_actor_cursor", "control_audit", ["company_id", "actor_id", "id"])
    op.create_index("ix_control_audit_entity_cursor", "control_audit", ["company_id", "entity", "id"])
    op.execute("""
        CREATE FUNCTION erp_control_audit_guard() RETURNS trigger LANGUAGE plpgsql AS $$
        BEGIN
            RAISE EXCEPTION 'Immutable control audit history' USING ERRCODE='23514';
        END $$;
    """)
    op.execute("""CREATE TRIGGER control_audit_protect BEFORE UPDATE OR DELETE OR TRUNCATE ON control_audit
                  FOR EACH STATEMENT EXECUTE FUNCTION erp_control_audit_guard()""")
    for stmt in (_SCOPES, _CAPTURE, _ACCESS):
        op.execute(stmt.replace("__SCHEMA__", schema))
    op.execute("""REVOKE ALL ON FUNCTION erp_control_audit_guard(), erp_control_audit(),
        erp_audit_scopes(text,jsonb), erp_control_access(integer,integer,text,integer,text,text)
        FROM PUBLIC, erp_user""")
    op.execute("REVOKE ALL ON control_audit FROM PUBLIC, erp_user")
    op.execute("REVOKE ALL ON SEQUENCE control_audit_id_seq FROM PUBLIC, erp_user")
    op.execute("GRANT SELECT ON control_audit TO erp_user")
    op.execute("GRANT EXECUTE ON FUNCTION erp_control_access(integer,integer,text,integer,text,text) TO erp_user")
    for name in _TABLES:
        op.execute(f"""CREATE TRIGGER control_audit_row AFTER INSERT OR UPDATE OR DELETE ON {name}
            FOR EACH ROW EXECUTE FUNCTION erp_control_audit()""")
        op.execute(f"""CREATE TRIGGER control_audit_clear BEFORE TRUNCATE ON {name}
            FOR EACH STATEMENT EXECUTE FUNCTION erp_control_audit()""")


def downgrade():
    op.execute("LOCK TABLE control_audit IN ACCESS EXCLUSIVE MODE")
    op.execute("""DO $$ BEGIN
        IF EXISTS (SELECT 1 FROM control_audit) THEN
            RAISE EXCEPTION 'Cannot remove control audit history' USING ERRCODE='23514';
        END IF;
    END $$""")
    for name in _TABLES:
        op.execute(f"DROP TRIGGER control_audit_row ON {name}")
        op.execute(f"DROP TRIGGER control_audit_clear ON {name}")
    op.drop_table("control_audit")
    op.execute("""DROP FUNCTION erp_control_access(integer,integer,text,integer,text,text), erp_control_audit(),
        erp_control_audit_guard(), erp_audit_scopes(text,jsonb)""")

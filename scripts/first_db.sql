-- Only during installation, after a fresh migration of the launcher's own cluster.
BEGIN;
SET LOCAL search_path = pg_catalog, public;
DO $guard$
BEGIN
    IF current_database() <> 'erp_workspace' OR current_user <> 'erp_bootstrap'
       OR current_setting('listen_addresses') <> '' OR inet_server_addr() IS NOT NULL
       OR current_setting('data_directory') <> current_setting('unix_socket_directories') || '/pg'
       OR pg_get_userbyid((SELECT datdba FROM pg_database WHERE datname=current_database())) <> current_user
       OR EXISTS (SELECT FROM public.companies) OR EXISTS (SELECT FROM public.users)
       OR (SELECT version_num FROM public.alembic_version) IS DISTINCT FROM 'p21ex261214'
    THEN
        RAISE EXCEPTION 'Unverified local installation';
    END IF;
END
$guard$;
-- The provisioning transaction in release_setup needs ownership of these
-- two tables and locks on membership and role tables. Never run the web
-- application as this user, or make it a member of this role.
ALTER TABLE public.users OWNER TO erp_installer;
ALTER TABLE public.companies OWNER TO erp_installer;
GRANT SELECT, INSERT, UPDATE ON public.user_companies, public.user_company_roles,
    public.roles, public.permissions, public.role_permissions, public.user_roles TO erp_installer;
GRANT SELECT, INSERT ON public.accounts, public.accounting_rules,
    public.accounting_rule_lines TO erp_installer;
GRANT UPDATE (parent_id) ON public.accounts TO erp_installer;
GRANT SELECT ON public.alembic_version TO erp_installer;
GRANT USAGE ON SEQUENCE public.accounts_id_seq, public.accounting_rules_id_seq,
    public.accounting_rule_lines_id_seq, public.roles_id_seq, public.permissions_id_seq TO erp_installer;

-- Runtime permissions for local first use. Mirror the approved pilot lists
-- without ever changing the separate rehearsal's database identity guard.
GRANT SELECT ON
    public.accounting_periods,
    public.accounting_rule_lines,
    public.accounting_rules,
    public.accounts,
    public.alembic_version,
    public.bank_accounts,
    public.bank_statement_lines,
    public.bank_statement_reconciliation_active_links,
    public.bank_statement_reconciliations,
    public.bank_statements,
    public.cash_desk_opening_evidence,
    public.cash_desk_opening_reviews,
    public.cash_desks,
    public.companies,
    public.contracts,
    public.counterparties,
    public.counterparty_open_items,
    public.departments,
    public.document_lines,
    public.documents,
    public.fixed_asset_acquisition_costs,
    public.fixed_asset_card_history,
    public.fixed_asset_commissionings,
    public.fixed_asset_depreciations,
    public.fixed_asset_disposals,
    public.fixed_asset_groups,
    public.fixed_asset_opening_balances,
    public.fixed_asset_repair_improvements,
    public.fixed_asset_revaluation_impairments,
    public.fixed_assets,
    public.inventory_cost_entries,
    public.invoice_fulfillment_allocations,
    public.journal_entries,
    public.journal_entry_lines,
    public.moving_average_balances,
    public.moving_average_movements,
    public.opening_balance_details,
    public.opening_balances,
    public.order_vat_advances,
    public.payment_settlement_allocations,
    public.payments,
    public.payroll_advances,
    public.payroll_disbursements,
    public.payroll_insurance_funding,
    public.payroll_recipient_remittances,
    public.payroll_severance_adjustment_journals,
    public.permissions,
    public.products,
    public.purchase_landed_cost_valuation_events,
    public.purchase_return_input_vat_credit_correction_events,
    public.purchase_return_recognition_events,
    public.purchase_return_vat_adjustment_events,
    public.purchase_value_correction_fifo_impact_events,
    public.purchase_value_correction_input_vat_credit_correction_events,
    public.purchase_value_correction_ma_replay_events,
    public.purchase_value_correction_vat_adjustment_events,
    public.role_permissions,
    public.roles,
    public.sales_recognition_events,
    public.sales_return_cost_restoration_events,
    public.sales_return_recognition_events,
    public.stock_balances,
    public.stock_ledger,
    public.stock_lots,
    public.tax_calculations,
    public.tax_credit_evidence,
    public.tax_invoice_correction_lines,
    public.tax_invoice_correction_registration_events,
    public.tax_invoice_corrections,
    public.tax_invoice_credit_evidence_links,
    public.tax_invoice_lines,
    public.tax_invoice_registration_events,
    public.tax_invoices,
    public.tax_recognition_events,
    public.trade_document_lines,
    public.trade_documents,
    public.trade_fulfillment_lines,
    public.trade_return_events,
    public.trade_value_correction_events,
    public.user_companies,
    public.user_company_roles,
    public.user_roles,
    public.users,
    public.vat_advance_bridge_events,
    public.warehouse_transfer_lines,
    public.warehouse_transfer_valuation_layers,
    public.warehouses
    TO erp_user;
GRANT INSERT ON
    public.bank_statement_lines,
    public.bank_statement_reconciliation_active_links,
    public.bank_statement_reconciliations,
    public.bank_statements,
    public.counterparties,
    public.journal_entries,
    public.journal_entry_lines,
    public.payments,
    public.trade_document_lines,
    public.trade_documents
    TO erp_user;
GRANT UPDATE ON public.journal_entries,
    public.payments TO erp_user;
GRANT UPDATE (id) ON
    public.accounting_periods,
    public.accounts,
    public.bank_accounts,
    public.bank_statement_lines,
    public.cash_desk_opening_evidence,
    public.cash_desks,
    public.companies,
    public.journal_entry_lines,
    public.payment_settlement_allocations
    TO erp_user;
GRANT USAGE ON SEQUENCE
    public.bank_statement_lines_id_seq,
    public.bank_statement_reconciliation_active_links_id_seq,
    public.bank_statement_reconciliations_id_seq,
    public.bank_statements_id_seq,
    public.counterparties_id_seq,
    public.journal_entries_id_seq,
    public.journal_entry_lines_id_seq,
    public.payments_id_seq,
    public.trade_document_lines_id_seq,
    public.trade_documents_id_seq
    TO erp_user;

-- Directory and employee cards. Existing API permissions are enforced separately.
GRANT UPDATE (name, edrpou, vat_number, salary_payment_day) ON public.companies TO erp_user;
GRANT SELECT (id, employee_id, company_id, document_kind, internal_registration_id, received_on)
    ON public.payroll_psp_documents TO erp_user;
GRANT SELECT (id, employee_id, company_id, case_start, issued_on, status)
    ON public.payroll_insurance_evidence TO erp_user;
GRANT SELECT ON public.payroll_periods TO erp_user;
GRANT SELECT (company_id, employment_contract_id, payroll_period_id) ON public.payroll_inputs TO erp_user;
GRANT SELECT ON public.employees, public.employment_contracts, public.employment_events,
    public.employee_salary_rates, public.hr_changes TO erp_user;
GRANT INSERT ON public.products, public.warehouses, public.contracts, public.bank_accounts,
    public.cash_desks, public.employees, public.employment_contracts, public.employment_events,
    public.employee_salary_rates, public.hr_changes TO erp_user;
GRANT UPDATE ON public.employees TO erp_user;
GRANT UPDATE (id) ON public.employment_contracts, public.employee_salary_rates TO erp_user;
GRANT USAGE ON SEQUENCE public.products_id_seq, public.warehouses_id_seq,
    public.contracts_id_seq, public.bank_accounts_id_seq, public.cash_desks_id_seq,
    public.employees_id_seq, public.employment_contracts_id_seq, public.employment_events_id_seq,
    public.employee_salary_rates_id_seq, public.hr_changes_id_seq TO erp_user;
-- Local opening wizard. The same API permissions and ledger guards apply.
GRANT SELECT ON public.year_end_closings, public.purchase_landed_cost_capitalizations,
    public.fixed_asset_locations, public.fixed_asset_responsible_persons TO erp_user;
GRANT INSERT ON public.accounting_periods, public.opening_balances, public.opening_balance_details,
    public.documents, public.document_lines, public.stock_ledger, public.stock_lots,
    public.stock_balances, public.counterparty_open_items, public.fixed_asset_opening_balances,
    public.fixed_assets, public.fixed_asset_groups, public.fixed_asset_card_history,
    public.fixed_asset_locations, public.fixed_asset_responsible_persons TO erp_user;
GRANT UPDATE (id) ON public.opening_balances TO erp_user;
GRANT UPDATE (quantity, updated_at) ON public.stock_balances TO erp_user;
GRANT UPDATE (acquisition_date, in_service_date, original_cost, status, updated_at)
    ON public.fixed_assets TO erp_user;
GRANT USAGE ON SEQUENCE public.accounting_periods_id_seq, public.opening_balances_id_seq,
    public.opening_balance_details_id_seq, public.documents_id_seq, public.document_lines_id_seq,
    public.stock_ledger_id_seq, public.stock_lots_id_seq, public.stock_balances_id_seq,
    public.counterparty_open_items_id_seq, public.fixed_asset_opening_balances_id_seq,
    public.fixed_assets_id_seq, public.fixed_asset_groups_id_seq, public.fixed_asset_card_history_id_seq,
    public.fixed_asset_locations_id_seq, public.fixed_asset_responsible_persons_id_seq TO erp_user;
-- Existing journal guards consult these identifiers on every posting.
GRANT SELECT (company_id, source_kind, request_key, id, created_by, correction_date)
    ON public.payroll_sick_correction_applications TO erp_user;
GRANT SELECT (company_id, application_id, journal_entry_id, replacement_calculation_id)
    ON public.payroll_sick_payroll_revisions TO erp_user;
GRANT SELECT (company_id, financial_proposal_id, decision, reviewer_id)
    ON public.payroll_severance_independent_reviews TO erp_user;
GRANT SELECT (company_id, recognition_journal_id) ON public.payroll_psp_recovery_reviews TO erp_user;
GRANT UPDATE (stock_document_id) ON public.opening_balance_details TO erp_user;
\ir scripts/team.sql
\ir scripts/team_otp.sql
COMMIT;

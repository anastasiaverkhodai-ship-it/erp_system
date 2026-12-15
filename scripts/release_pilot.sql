-- Only for a fresh, synthetic installation in the local release drill.
BEGIN;
SET LOCAL search_path = pg_catalog, public;
DO $guard$
BEGIN
    IF current_database() !~ '^erp_r3_copy_[0-9a-f]{16}$'
       OR current_setting('listen_addresses') <> ''
       OR current_setting('data_directory') !~ '/p13cluster_[a-z0-9_]{8}/pg$'
       OR current_user = 'erp_user'
       OR pg_get_userbyid((SELECT datdba FROM pg_database WHERE datname=current_database())) <> current_user
       OR EXISTS (SELECT FROM public.companies) OR EXISTS (SELECT FROM public.users)
    THEN
        RAISE EXCEPTION 'Only an empty local release rehearsal is allowed';
    END IF;
END
$guard$;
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
COMMIT;

-- Read-only preflight for the actual application role after migration.
-- sales is optional. No grants, session changes or inspection of company data.
WITH sources AS (
    SELECT 'reports' AS feature, unnest(ARRAY[
        'companies','users','user_companies','user_company_roles','permissions','role_permissions',
        'journal_entries','journal_entry_lines','accounts','accounting_periods','accounting_rules','documents',
        'sales_recognition_events','sales_return_recognition_events','tax_recognition_events',
        'vat_advance_bridge_events','tax_invoice_correction_lines','fixed_asset_depreciations',
        'fixed_asset_disposals','management_centers','management_reports'
    ]) AS rel
    UNION ALL SELECT 'departments', 'departments'
    UNION ALL SELECT 'sales', unnest(ARRAY[
        'products','counterparties','document_lines','accounting_rule_lines','inventory_cost_entries',
        'trade_documents','trade_fulfillment_lines','invoice_fulfillment_allocations','trade_return_events',
        'sales_return_cost_restoration_events','trade_value_correction_events','purchase_landed_cost_valuation_events',
        'purchase_value_correction_fifo_impact_events','purchase_value_correction_ma_replay_events'
    ])
), checks AS (
    SELECT feature, rel, to_regclass('public.' || rel) AS obj FROM sources
), issues AS (
    SELECT feature, rel, 'SELECT' AS requirement FROM checks
    WHERE NOT coalesce(has_table_privilege(obj, 'SELECT'), false)
    UNION ALL
    SELECT 'save', rel, 'row lock' FROM checks WHERE rel='companies'
        AND NOT coalesce(has_any_column_privilege(obj, 'UPDATE'), false)
    UNION ALL
    SELECT 'save', rel, 'INSERT' FROM checks WHERE rel IN ('management_centers','management_reports')
        AND NOT coalesce(has_table_privilege(obj, 'INSERT'), false)
    UNION ALL
    SELECT 'history', rel, 'unexpected change rights' FROM checks
    WHERE rel IN ('management_centers','management_reports')
        AND (has_table_privilege(obj, 'DELETE, TRUNCATE') OR has_any_column_privilege(obj, 'UPDATE'))
)
SELECT current_user AS runtime_role, feature, rel, requirement FROM issues ORDER BY feature, rel, requirement;

-- Run as the actual application role after migration, unchanged permissions only.
-- Empty result means the listed table/lock requirements are present.
WITH sources AS (
    SELECT unnest(ARRAY[
        'companies','users','user_companies','user_company_roles','permissions','role_permissions',
        'accounting_periods','accounts','journal_entries','journal_entry_lines',
        'sales_recognition_events','sales_return_recognition_events','tax_recognition_events',
        'vat_advance_bridge_events','tax_invoice_correction_lines',
        'fixed_assets','fixed_asset_groups','fixed_asset_acquisition_costs','fixed_asset_card_history',
        'fixed_asset_commissionings','fixed_asset_depreciations','fixed_asset_repair_improvements',
        'fixed_asset_disposals','fixed_asset_revaluation_impairments','fixed_asset_opening_balances',
        'profit_tax_profiles','profit_tax_drafts'
    ]) AS rel
), checks AS (
    SELECT rel, to_regclass('public.' || rel) AS obj FROM sources
), issues AS (
    SELECT rel, 'SELECT' AS requirement FROM checks
    WHERE NOT coalesce(has_table_privilege(obj, 'SELECT'), false)
    UNION ALL
    SELECT rel, 'row lock' FROM checks WHERE rel IN ('companies','accounting_periods')
        AND NOT coalesce(has_any_column_privilege(obj, 'UPDATE'), false)
    UNION ALL
    SELECT rel, 'INSERT' FROM checks WHERE rel IN ('profit_tax_profiles','profit_tax_drafts')
        AND NOT coalesce(has_table_privilege(obj, 'INSERT'), false)
    UNION ALL
    SELECT rel, 'unexpected history change rights' FROM checks
    WHERE rel IN ('profit_tax_profiles','profit_tax_drafts')
        AND (has_table_privilege(obj, 'DELETE, TRUNCATE') OR has_any_column_privilege(obj, 'UPDATE'))
)
SELECT current_user AS runtime_role, rel, requirement FROM issues ORDER BY rel, requirement;

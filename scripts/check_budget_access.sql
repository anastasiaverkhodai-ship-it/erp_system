-- Read-only preflight for the actual application role after migration.
-- Only check grants. Do not query business data or change permissions.
WITH sources AS (
    SELECT 'plan' AS feature, unnest(ARRAY[
        'companies','users','user_companies','user_company_roles','permissions','role_permissions',
        'budget_plans'
    ]) AS rel
    UNION ALL SELECT 'actuals', unnest(ARRAY[
        'journal_entries','journal_entry_lines','accounts','accounting_periods','accounting_rules','documents',
        'sales_recognition_events','sales_return_recognition_events','tax_recognition_events',
        'vat_advance_bridge_events','tax_invoice_correction_lines','fixed_asset_depreciations',
        'fixed_asset_disposals','payroll_severance_adjustment_journals','fx_events'
    ]) AS rel
), checks AS (
    SELECT feature, rel, to_regclass('public.' || rel) AS obj FROM sources
), issues AS (
    SELECT feature, rel, 'SELECT' AS requirement FROM checks
    WHERE NOT coalesce(has_table_privilege(obj, 'SELECT'), false)
    UNION ALL
    SELECT 'save', rel, 'row lock' FROM checks WHERE rel='companies'
        AND NOT coalesce(has_any_column_privilege(obj, 'UPDATE'), false)
    UNION ALL
    SELECT 'save', rel, 'INSERT' FROM checks WHERE rel='budget_plans'
        AND NOT coalesce(has_table_privilege(obj, 'INSERT'), false)
    UNION ALL
    SELECT 'history', rel, 'unexpected change rights' FROM checks
    WHERE rel='budget_plans'
        AND (has_table_privilege(obj, 'DELETE, TRUNCATE') OR has_any_column_privilege(obj, 'UPDATE'))
)
SELECT current_user AS runtime_role, feature, rel, requirement FROM issues ORDER BY feature, rel, requirement;

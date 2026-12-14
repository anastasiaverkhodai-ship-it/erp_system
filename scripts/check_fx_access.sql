-- Run as the application role. Check the existing treasury grants separately.
WITH needed AS (
    SELECT 'read' AS feature, unnest(ARRAY[
        'companies','users','user_companies','user_company_roles','permissions','role_permissions',
        'opening_balances','accounts','counterparties','bank_accounts','accounting_periods','journal_entries',
        'journal_entry_lines','treasury_events','bank_statement_lines','bank_statement_reconciliation_active_links',
        'payroll_recipient_remittances','fx_events'
    ]) AS rel
), checks AS (
    SELECT feature, rel, to_regclass('public.' || rel) AS obj FROM needed
), issues AS (
    SELECT feature, rel, 'SELECT' AS requirement FROM checks
    WHERE NOT coalesce(has_table_privilege(obj,'SELECT'), false)
    UNION ALL SELECT 'post', rel, 'INSERT' FROM checks
    WHERE rel IN ('journal_entries','journal_entry_lines','fx_events')
        AND NOT coalesce(has_table_privilege(obj,'INSERT'), false)
    UNION ALL SELECT 'post', rel, 'UPDATE' FROM checks
    WHERE rel='journal_entries' AND NOT coalesce(has_table_privilege(obj,'UPDATE'), false)
    UNION ALL SELECT 'post', rel, 'row lock' FROM checks
    WHERE rel IN ('companies','accounts','journal_entry_lines','accounting_periods')
        AND NOT coalesce(has_any_column_privilege(obj,'UPDATE'), false)
    UNION ALL SELECT 'history', rel, 'unexpected change rights' FROM checks
    WHERE rel='fx_events' AND (has_table_privilege(obj,'DELETE, TRUNCATE')
        OR has_any_column_privilege(obj,'UPDATE'))
    UNION ALL SELECT 'history', 'fx_company_fences', 'unexpected rights'
    WHERE has_table_privilege(to_regclass('public.fx_company_fences'),'SELECT, INSERT, UPDATE, DELETE, TRUNCATE')
)
SELECT current_user AS runtime_role, feature, rel, requirement FROM issues ORDER BY feature, rel, requirement;

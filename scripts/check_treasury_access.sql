-- Inspect permissions for treasury under the application role. No data reads or grants.
WITH sources AS (
    SELECT 'read' AS feature, unnest(ARRAY[
        'companies','users','user_companies','user_company_roles','permissions','role_permissions',
        'accounts','journal_entries','journal_entry_lines','accounting_periods','counterparties',
        'payments','payment_settlement_allocations','contracts','order_vat_advances','treasury_events'
    ]) AS rel
    UNION ALL SELECT 'balances', unnest(ARRAY[
        'bank_accounts','bank_statements','bank_statement_lines','bank_statement_reconciliations',
        'bank_statement_reconciliation_active_links','cash_desks','cash_desk_opening_evidence',
        'cash_desk_opening_reviews','payroll_disbursements','payroll_advances','payroll_bank_batches',
        'payroll_bank_batch_allocations','payroll_recipient_remittances','payroll_insurance_funding'
    ])
), checks AS (
    SELECT feature, rel, to_regclass('public.' || rel) AS obj FROM sources
), writes AS (
    SELECT rel, obj FROM checks WHERE rel IN (
        'payments','treasury_events','journal_entries','journal_entry_lines',
        'bank_statement_reconciliations','bank_statement_reconciliation_active_links'
    )
), sequences AS (
    SELECT rel, pg_get_serial_sequence(obj::text,'id') AS seq FROM writes
    WHERE obj IS NOT NULL AND rel <> 'treasury_events'
), issues AS (
    SELECT feature, rel, 'SELECT' AS requirement FROM checks
    WHERE NOT coalesce(has_table_privilege(obj, 'SELECT'), false)
    UNION ALL SELECT 'save', rel, 'INSERT' FROM writes
    WHERE NOT coalesce(has_table_privilege(obj,'INSERT'), false)
    UNION ALL SELECT 'save', rel, 'sequence USAGE' FROM sequences
    WHERE seq IS NOT NULL AND NOT coalesce(has_sequence_privilege(seq,'USAGE, UPDATE'), false)
    UNION ALL SELECT 'post', rel, 'UPDATE' FROM writes
    WHERE rel IN ('payments','journal_entries') AND NOT coalesce(has_table_privilege(obj,'UPDATE'), false)
    UNION ALL SELECT 'post', rel, 'row lock' FROM checks
    WHERE rel IN ('bank_accounts','cash_desks','bank_statement_lines','accounts','journal_entry_lines',
                  'payment_settlement_allocations','cash_desk_opening_evidence')
        AND NOT coalesce(has_any_column_privilege(obj,'UPDATE'), false)
    UNION ALL SELECT 'history', rel, 'unexpected change rights' FROM checks
    WHERE rel='treasury_events'
        AND (has_table_privilege(obj,'DELETE, TRUNCATE') OR has_any_column_privilege(obj,'UPDATE'))
)
SELECT current_user AS runtime_role, feature, rel, requirement FROM issues ORDER BY feature, rel, requirement;

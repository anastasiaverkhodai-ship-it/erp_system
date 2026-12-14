-- Run as the application role. Read-only preflight for the complete control panel.
-- Existing business operations still require the original, separate grants.
WITH needed AS (
    SELECT unnest(ARRAY[
        'companies','users','user_companies','user_company_roles','role_permissions','permissions',
        'control_events','control_audit','payments','bank_accounts','cash_desks','contracts','counterparties',
        'trade_documents','trade_document_lines','documents','document_lines','accounting_rules',
        'accounting_rule_lines','accounting_periods'
    ]) AS rel
), checks AS (
    SELECT rel, to_regclass('public.' || rel) AS obj FROM needed
), issues AS (
    SELECT rel, 'SELECT' AS requirement FROM checks
    WHERE NOT coalesce(has_table_privilege(obj,'SELECT'), false)
    UNION ALL SELECT rel, 'INSERT' FROM checks
    WHERE rel='control_events' AND NOT coalesce(has_table_privilege(obj,'INSERT'), false)
    UNION ALL SELECT rel, 'unexpected edit rights' FROM checks
    WHERE rel IN ('control_events','control_audit') AND
        (has_table_privilege(obj,'DELETE, TRUNCATE') OR has_any_column_privilege(obj,'UPDATE')
         OR (rel='control_audit' AND has_any_column_privilege(obj,'INSERT')))
    UNION ALL SELECT 'control_fences', 'unexpected rights'
      WHERE has_table_privilege(to_regclass('public.control_fences'),'SELECT, INSERT, UPDATE, DELETE, TRUNCATE')
    UNION ALL SELECT name, 'EXECUTE' FROM unnest(ARRAY[
      'erp_control_card(integer,text,integer)',
      'erp_control_access(integer,integer,text,integer,text,text)'
    ]) name WHERE NOT coalesce(has_function_privilege(to_regprocedure('public.'||name), 'EXECUTE'),false)
)
SELECT * FROM issues ORDER BY 1,2;

-- Run read-only as the application role. Transactions still require the grants of the original modules.
WITH sources AS (
  SELECT rel, to_regclass('public.'||rel) AS obj, writable FROM (
    SELECT unnest(ARRAY['companies','users','user_companies','permissions','user_company_roles','role_permissions',
      'bank_accounts','accounting_periods','products','warehouses','contracts']) AS rel, false AS writable
    UNION ALL SELECT unnest(ARRAY['payments','trade_documents','trade_document_lines','counterparties',
      'bank_statements','bank_statement_lines','exchange_files','exchange_events']), true
  ) t
), issues AS (
  SELECT rel,'SELECT' AS requirement FROM sources WHERE NOT coalesce(has_table_privilege(obj,'SELECT'),false)
  UNION ALL SELECT rel,'INSERT' FROM sources WHERE writable AND NOT coalesce(has_table_privilege(obj,'INSERT'),false)
  UNION ALL SELECT rel,'UPDATE(id)' FROM sources WHERE CASE WHEN rel='bank_accounts'
    THEN NOT coalesce(has_column_privilege(obj,'id','UPDATE'),false) ELSE false END
  UNION ALL SELECT rel,'USAGE sequence' FROM sources WHERE CASE WHEN writable AND obj IS NOT NULL AND rel NOT LIKE 'exchange_%'
    THEN NOT coalesce(has_sequence_privilege(pg_get_serial_sequence('public.'||rel,'id'),'USAGE'),false) ELSE false END
  UNION ALL SELECT rel,'unexpected modification rights' FROM sources WHERE rel IN ('exchange_files','exchange_events')
    AND (has_table_privilege(obj,'DELETE, TRUNCATE') OR has_any_column_privilege(obj,'UPDATE'))
)
SELECT * FROM issues ORDER BY 1,2;

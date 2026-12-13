"""Bind the internal 4DF v1 transport, applicant and cell membership to retained sources."""
from alembic import op

revision = 'p13xmlsrc261212'
down_revision = 'p13debtadv261212'
branch_labels = None
depends_on = None

VERIFY_SOURCE = r"""
CREATE FUNCTION erp_regxml_require_source() RETURNS trigger LANGUAGE plpgsql AS $$
DECLARE
    source jsonb := NEW.source_snapshot;
    req jsonb := NEW.request;
    declared jsonb := jsonb_strip_nulls((req->'header') - 'source_reference'::text);
    office text := req->>'tax_office_code';
    wanted jsonb;
    actual jsonb;
    parsed xml;
    n integer;
BEGIN
    -- The preceding insert trigger verifies identity, source amounts and the
    -- full employee set. This comparison binds the remaining declaration.
    IF jsonb_typeof(req->'header') IS DISTINCT FROM 'object'
       OR jsonb_typeof(req->'document_number') IS DISTINCT FROM 'number'
       OR (req->>'document_number') !~ '^[1-9][0-9]{0,5}$'
       OR office IS NULL OR office !~ '^[0-9]{4}$'
       OR (declared - ARRAY['filing_date','report_number','territorial_code',
             'director_identity','director_name','accountant_identity','accountant_name']) <> '{}'::jsonb
       OR NOT (declared ?& ARRAY['filing_date','report_number','territorial_code',
             'director_identity','director_name'])
       OR (declared ? 'accountant_identity') <> (declared ? 'accountant_name')
       OR source->'header' IS DISTINCT FROM (declared || jsonb_build_object(
            'company_name', source#>>'{company,name}',
            'company_tax_number', source#>>'{company,edrpou}',
            'employment_count', jsonb_array_length(source->'employee_ids'),
            'civil_contract_count', 0))
       OR source->'header_provenance' IS DISTINCT FROM (
           (SELECT jsonb_object_agg(k, jsonb_build_object(
               'status','OPERATOR_DECLARATION_PENDING_AUTHORITY',
               'source_reference',req#>>'{header,source_reference}'))
             FROM jsonb_object_keys(declared || jsonb_build_object('tax_office_code',true)) AS a(k))
           || jsonb_build_object(
               'company_name', jsonb_build_object('status','NATIVE_COMPANY_SNAPSHOT','company_id',NEW.company_id),
               'company_tax_number', jsonb_build_object('status','NATIVE_COMPANY_SNAPSHOT','company_id',NEW.company_id),
               'employment_count', jsonb_build_object('status','NATIVE_CLASSIFIED_PAYROLL_EMPLOYEE_COUNT',
                   'employee_ids',source->'employee_ids'),
               'civil_contract_count', jsonb_build_object('status','ZERO_WITHIN_SUPPORTED_STANDARD_PAYROLL_SCOPE_ONLY')))
       OR length(btrim(coalesce(req#>>'{header,source_reference}',''))) < 8 THEN
        RAISE EXCEPTION 'Internal 4DF declaration source mismatch' USING ERRCODE='23514';
    END IF;

    -- Corrections may exclude the prior snapshot's rows. Compare
    -- live orders only to the complete current packet, never to exclusions.
    IF jsonb_typeof(source->'employment_events') IS DISTINCT FROM 'array' OR EXISTS (
        WITH jobs AS (
            SELECT c.id, c.employee_id, c.start_date, c.end_date, p.start_date AS lo, p.end_date AS hi
              FROM employment_contracts c JOIN payroll_periods p ON p.company_id=c.company_id
             WHERE c.company_id=NEW.company_id AND p.id=NEW.payroll_period_id
               AND c.id IN (SELECT value::integer FROM jsonb_array_elements_text(source->'contract_ids'))
        ), actual AS (
            SELECT j.employee_id, e.id, e.company_id, e.employment_contract_id,
                   e.event_type, e.effective_date, e.order_number, e.order_date
              FROM jobs j JOIN employment_events e ON e.employment_contract_id=j.id
             WHERE e.company_id=NEW.company_id AND e.event_type IN ('hire','termination')
               AND e.effective_date BETWEEN j.lo AND j.hi
               AND NOT EXISTS (SELECT 1 FROM employment_events r
                    WHERE r.company_id=e.company_id AND r.reversal_of_id=e.id)
        ), supplied AS (
            SELECT e.* FROM jsonb_to_recordset(source->'employment_events') AS e(
                id integer, company_id integer, employment_contract_id integer,
                event_type text, effective_date date, order_number text, order_date date)
        ), required AS (
            SELECT id, 'hire' AS kind, start_date AS day FROM jobs WHERE start_date BETWEEN lo AND hi
            UNION ALL
            SELECT id, 'termination', end_date FROM jobs WHERE end_date BETWEEN lo AND hi
        ), by_employee AS (
            SELECT employee_id, count(*) FILTER (WHERE event_type='hire') AS hires,
                   count(*) FILTER (WHERE event_type='termination') AS ends,
                   min(effective_date) FILTER (WHERE event_type='hire') AS hired,
                   min(effective_date) FILTER (WHERE event_type='termination') AS ended,
                   jsonb_agg(id ORDER BY id) AS ids FROM actual GROUP BY employee_id
        )
        SELECT 1 FROM (
            (SELECT id, company_id, employment_contract_id, event_type, effective_date, order_number, order_date
                FROM actual EXCEPT ALL SELECT * FROM supplied)
            UNION ALL
            (SELECT * FROM supplied EXCEPT ALL
                SELECT id, company_id, employment_contract_id, event_type, effective_date, order_number, order_date FROM actual)
        ) mismatched
        UNION ALL
        SELECT 1 FROM (
            (SELECT * FROM required EXCEPT ALL SELECT employment_contract_id,event_type,effective_date FROM actual)
            UNION ALL
            (SELECT employment_contract_id,event_type,effective_date FROM actual EXCEPT ALL SELECT * FROM required)
        ) wrong_job
        UNION ALL
        SELECT 1 FROM jsonb_array_elements(source#>'{original_packet,rows}') AS f(item)
            LEFT JOIN by_employee b ON b.employee_id=(item->>'employee_id')::integer
         WHERE item->>'role'='financial' AND
            (b.hires>1 OR b.ends>1 OR (item#>>'{values,hire_date}') IS DISTINCT FROM to_char(b.hired,'YYYY-MM-DD')
             OR (item#>>'{values,termination_date}') IS DISTINCT FROM to_char(b.ended,'YYYY-MM-DD')
             OR (item#>'{provenance,native_employment_event_ids}') IS DISTINCT FROM coalesce(b.ids,'[]'::jsonb))
    ) THEN
        RAISE EXCEPTION 'Internal 4DF employment source mismatch' USING ERRCODE='23514';
    END IF;

    -- Earlier triggers have checked the encoding, period and document type.
    parsed := xmlparse(document convert_from(NEW.xml_bytes, 'UTF8'));
    wanted := jsonb_build_object(
        'TIN', source#>>'{company,edrpou}', 'C_DOC','J05','C_DOC_SUB','104','C_DOC_VER','11',
        'C_DOC_TYPE','0','C_DOC_CNT',req->>'document_number',
        'C_REG',left(office,2)::integer::text,'C_RAJ',right(office,2)::integer::text,
        'C_STI_ORIG',office,'PERIOD_TYPE','1',
        'PERIOD_MONTH',substring(source->>'reporting_month',6,2)::integer::text,
        'PERIOD_YEAR',left(source->>'reporting_month',4),
        'C_DOC_STAN',CASE NEW.document_type WHEN 'original' THEN '1' WHEN 'new' THEN '2' ELSE '3' END,
        'D_FILL',to_char((declared->>'filing_date')::date,'DDMMYYYY'));
    SELECT count(*), jsonb_object_agg(t.tag, CASE WHEN t.invalid THEN NULL ELSE t.val END)
    INTO n,actual FROM XMLTABLE('/DECLAR/DECLARHEAD/*' PASSING parsed
        COLUMNS tag text PATH 'name(.)', val text PATH 'string(.)',
          invalid boolean PATH 'boolean(*|@*) or boolean(namespace-uri(.))') t;
    IF n<>14 OR actual IS DISTINCT FROM wanted OR xpath_exists('/DECLAR/@* | /DECLAR/*/@*', parsed) THEN
        RAISE EXCEPTION 'Internal 4DF transport source mismatch' USING ERRCODE='23514';
    END IF;

    -- Only the supported section I can have row numbers. Reject extra
    -- cells outside the emitted row range, duplicate tags and placeholder
    -- values for optional cells that were never present in the packet.
    IF EXISTS (
        WITH cells AS (
          SELECT tag, pos, attrs, malformed, val FROM XMLTABLE('/DECLAR/DECLARBODY/*' PASSING parsed
            COLUMNS tag text PATH 'name(.)', pos text PATH '@ROWNUM',
                attrs integer PATH 'count(@*)', val text PATH 'string(.)',
                malformed boolean PATH 'boolean(*) or boolean(namespace-uri(.))') t
        ), tagged AS (
          SELECT c.*, count(*) OVER (PARTITION BY tag,pos) copies FROM cells c
        )
        SELECT 1 FROM tagged c
         WHERE c.malformed OR c.val IS NULL OR c.val='' OR c.copies<>1
          OR CASE WHEN c.tag IN ('T1RXXXXG02','T1RXXXXG03A','T1RXXXXG03','T1RXXXXG04A',
                     'T1RXXXXG04','T1RXXXXG5A','T1RXXXXG5','T1RXXXXG05','T1RXXXXG08',
                     'T1RXXXXG09','T1RXXXXG06D','T1RXXXXG07D')
               THEN c.attrs<>1 OR c.pos IS NULL OR CASE WHEN c.pos ~ '^[1-9][0-9]{0,4}$'
                   THEN c.pos::integer > jsonb_array_length(NEW.manifest#>'{emitted_packet,rows}')
                   ELSE true END
               ELSE c.attrs<>0 OR c.tag NOT IN ('HZ','HZN','HZU','HZY','HZM','HNAME','HTIN','HKBOS',
                   'HBOS','HKBUH','HBUH','HKATOTTG','R00G01I','R00G02I','HNUM','HFILL',
                   'R01G03A','R01G03','R01G04A','R01G04','R01G5A','R01G5') END
    ) THEN
        RAISE EXCEPTION 'Internal 4DF cell outside supported source' USING ERRCODE='23514';
    END IF;
    RETURN NEW;
END $$;
"""


def upgrade():
    op.execute(VERIFY_SOURCE)
    op.execute("CREATE TRIGGER trg_regxml_source BEFORE INSERT ON payroll_regulatory_artifacts "
               "FOR EACH ROW EXECUTE FUNCTION erp_regxml_require_source()")


def downgrade():
    op.execute("DROP TRIGGER trg_regxml_source ON payroll_regulatory_artifacts")
    op.execute("DROP FUNCTION erp_regxml_require_source()")

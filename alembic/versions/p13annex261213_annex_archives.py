"""Retain internal previews, never regulatory submissions.

The service independently renders the archive against the complete request.
The database checks retained controls, retained XML and the native draft scope.
Source bytes supplied by the reviewer stay outside the archive.
"""

from alembic import op
import sqlalchemy as sa


revision = "p13annex261213"
down_revision = "p13profiles261213"
branch_labels = None
depends_on = None


_GUARD = r"""
CREATE FUNCTION erp_annex_archive_guard() RETURNS trigger
LANGUAGE plpgsql SET search_path = pg_catalog, __SCHEMA__, pg_temp AS $$
DECLARE
    org record;
    report record;
    period_row record;
    packet jsonb;
    meta jsonb;
    proof jsonb;
    mode text;
    code text;
    xsd text;
    flags jsonb;
    n integer;
    row_total integer;
    raw text;
    doc xml;
    head jsonb;
    office text;
    stamp text;
    grp record;
    scalars jsonb;
    allowed text[];
    required text[];
    marker text;
    amount_key text;
    amount numeric;
    totals jsonb := '{}';
    delta jsonb := '{}';
    physical jsonb := '{}';
    pair jsonb;
    field text;
    money constant jsonb := '{"16":"gross_accrued","17":"usc_base","18":"minimum_base_difference","20":"usc_accrued"}';
BEGIN
    IF TG_OP <> 'INSERT' THEN
        RAISE EXCEPTION 'Annex archive is append-only' USING ERRCODE = '23514';
    END IF;
    NEW.created_at := clock_timestamp();
    SELECT name, edrpou INTO org FROM companies
      WHERE id=NEW.company_id AND is_active FOR SHARE;
    IF NOT FOUND OR (org.edrpou ~ '^[0-9]{8}$') IS NOT TRUE THEN
        RAISE EXCEPTION 'Active company with registration required' USING ERRCODE = '23514';
    END IF;
    SELECT report_kind AS kind, payroll_period_id, revision INTO report
      FROM payroll_regulatory_reports
      WHERE company_id=NEW.company_id AND id=NEW.report_id AND status='draft'
        AND generated_by IS NULL AND generated_at IS NULL AND report_kind IN ('d1','d5','d6')
      FOR UPDATE;
    IF NOT FOUND OR EXISTS (
        SELECT 1 FROM payroll_regulatory_report_rows
        WHERE company_id=NEW.company_id AND payroll_regulatory_report_id=NEW.report_id
    ) THEN
        RAISE EXCEPTION 'Empty scoped annex draft required' USING ERRCODE = '23514';
    END IF;
    SELECT id, year, month, start_date, end_date INTO period_row FROM payroll_periods
      WHERE company_id=NEW.company_id AND id=report.payroll_period_id AND status='finalized'
        AND start_date >= DATE '2026-07-01' AND start_date = make_date(year, month, 1)
        AND end_date = (start_date + interval '1 month - 1 day')::date FOR SHARE;
    IF NOT FOUND THEN
        RAISE EXCEPTION 'Full finalized reporting month required' USING ERRCODE = '23514';
    END IF;
    PERFORM 1 FROM users WHERE id=NEW.actor_id AND is_active FOR SHARE;
    IF NOT FOUND THEN
        RAISE EXCEPTION 'Active archive actor required' USING ERRCODE = '42501';
    END IF;

    IF octet_length(NEW.content) NOT BETWEEN 1 AND 33554432
       OR encode(sha256(NEW.content),'hex') IS DISTINCT FROM NEW.archive_sha256 THEN
        RAISE EXCEPTION 'Invalid archive fingerprint' USING ERRCODE = '23514';
    END IF;
    raw := convert_from(NEW.content,'UTF8');
    IF raw IS NOT JSON OBJECT WITH UNIQUE KEYS THEN
        RAISE EXCEPTION 'Unique JSON object required' USING ERRCODE = '23514';
    END IF;
    packet := raw::jsonb;
    meta := packet->'preview';
    mode := packet->>'document_type';
    code := CASE report.kind WHEN 'd1' THEN 'J0510111' WHEN 'd5' THEN 'J0510511' ELSE 'J0510611' END;
    xsd := CASE report.kind
        WHEN 'd1' THEN '567d002432ea80527f62c488861a7bfc6901fbd177e01f080fb0b83bbd3f3aec'
        WHEN 'd5' THEN '8e624643d369d75d44d7b64c95a0771a0e2cd40be0c3d36e4744937bf7e18400'
        ELSE 'a37449eda57ca8a69d5740f521e820b7e652e7268323c321f61fb0595fab48f3' END;
    IF (mode IN ('original','new','correction')) IS NOT TRUE
       OR jsonb_typeof(meta) IS DISTINCT FROM 'object'
       OR jsonb_typeof(packet->'xml_base64') IS DISTINCT FROM 'string'
       OR packet - ARRAY['preview','xml_base64'] IS DISTINCT FROM jsonb_build_object(
           'schema','payroll-internal-draft-xml-v1','document_type',mode,'schema_sha256',xsd,
           'common_types_sha256','f53226747bda74c793f2fd9e9b55d55e5073219f866b2cd29c10e60ba340fef1',
           'field_contract_sha256','0bdd53a23de2ee0837c64cfe9400427b844fe20097510031cfa9c75ef1ac7faa') THEN
        RAISE EXCEPTION 'Unrecognized annex packet' USING ERRCODE = '23514';
    END IF;
    flags := jsonb_build_object(
        'official_generation','BLOCKED','statutory_mapping_approved',false,'regulator_accepted',false,
        'structure_valid',true,'form_code',code,'document_sha256',NEW.xml_sha256,
        'draft_scope',jsonb_build_object('company_id',NEW.company_id,'report_id',NEW.report_id,
            'kind',report.kind,'period_id',period_row.id,'revision',report.revision,
            'reporting_month',to_char(period_row.start_date,'YYYY-MM')));
    IF jsonb_typeof(meta->'input_sha256') IS DISTINCT FROM 'string'
       OR (meta->>'input_sha256' ~ '^[0-9a-f]{64}$') IS NOT TRUE
       OR jsonb_typeof(meta->'row_count') IS DISTINCT FROM 'number'
       OR (meta->>'row_count' ~ '^[1-9][0-9]{0,4}$') IS NOT TRUE
       OR jsonb_typeof(meta->'unresolved_dependencies') IS DISTINCT FROM 'array'
       OR (meta->'unresolved_dependencies' @> '["INDEPENDENT_DECLARATION_AND_ROW_SOURCE_REVIEW",
                "FORM_APPLICABILITY","REPORT_HEADER_SOURCE_BINDING"]'::jsonb) IS NOT TRUE THEN
        RAISE EXCEPTION 'Missing annex controls' USING ERRCODE = '23514';
    END IF;
    row_total := (meta->>'row_count')::int;
    IF row_total > 10000 THEN
        RAISE EXCEPTION 'Too many annex rows' USING ERRCODE = '23514';
    END IF;
    IF mode='original' THEN
        flags := flags || jsonb_build_object('status','INTERNAL_PREVIEW_NOT_FOR_FILING',
            'field_contract_sha256',packet->>'field_contract_sha256');
        IF meta - ARRAY['input_sha256','unresolved_dependencies','row_count','totals','verified_row_dependencies']
               IS DISTINCT FROM flags
           OR jsonb_typeof(meta->'verified_row_dependencies') IS DISTINCT FROM 'object'
           OR (report.kind <> 'd5' AND meta->'verified_row_dependencies' <> '{}'::jsonb)
           OR EXISTS (SELECT 1 FROM jsonb_each(meta->'verified_row_dependencies')
                      WHERE key !~ '^[1-9][0-9]{0,4}$' OR key::int > row_total
                         OR value - 'DATED_D5_PROFESSION' <> '{}'::jsonb
                         OR jsonb_typeof(value->'DATED_D5_PROFESSION') IS DISTINCT FROM 'array') THEN
            RAISE EXCEPTION 'Invalid original metadata' USING ERRCODE = '23514';
        END IF;
    ELSE
        flags := flags || jsonb_build_object('status','INTERNAL_CANDIDATE_NOT_FOR_FILING','report_type',mode);
        proof := meta->'source_proof';
        IF meta - ARRAY['input_sha256','unresolved_dependencies','row_count','original_positions',
                        'source_proof','physical_totals','signed_reconciliation'] IS DISTINCT FROM flags
           OR jsonb_typeof(proof) IS DISTINCT FROM 'object'
           OR NOT (proof ?& ARRAY['original_sha256','receipt_evidence_sha256','deadline_evidence_sha256'])
           OR proof - ARRAY['original_sha256','receipt_evidence_sha256','deadline_evidence_sha256',
                            'succession_evidence_sha256'] <> '{}'::jsonb
           OR EXISTS (SELECT 1 FROM jsonb_each(proof)
                      WHERE jsonb_typeof(value)<>'string' OR value#>>'{}' !~ '^[0-9a-f]{64}$')
           OR (proof ? 'succession_evidence_sha256' AND mode <> 'correction')
           OR NOT (meta->'unresolved_dependencies' @> '["AUTHENTIC_ACCEPTED_REPORT_ROW_LINEAGE",
                "INDEPENDENT_DEADLINE_REVIEW","CORRECTION_HEADER_AND_TOTALS_APPROVAL",
                "INDEPENDENT_SIGNING_AUTHORITY_REVIEW"]'::jsonb)
           OR jsonb_typeof(meta->'original_positions') IS DISTINCT FROM 'array'
           OR 2 * jsonb_array_length(meta->'original_positions') <> row_total
           OR EXISTS (SELECT 1 FROM (
                SELECT value, lag(value) OVER (ORDER BY ord) AS prior
                FROM jsonb_array_elements(meta->'original_positions') WITH ORDINALITY AS a(value,ord)
              ) positions WHERE jsonb_typeof(value)<>'number' OR value::text !~ '^[1-9][0-9]{0,4}$'
               OR value::text::integer > 10000 OR value <= prior) THEN
            RAISE EXCEPTION 'Invalid replacement metadata' USING ERRCODE = '23514';
        END IF;
    END IF;

    raw := convert_from(decode(packet->>'xml_base64','base64'),'UTF8');
    IF octet_length(raw) NOT BETWEEN 1 AND 4000000
       OR replace(encode(convert_to(raw,'UTF8'),'base64'),chr(10),'') <> packet->>'xml_base64'
       OR encode(sha256(convert_to(raw,'UTF8')),'hex') IS DISTINCT FROM NEW.xml_sha256
       OR NOT starts_with(raw, '<?xml version=''1.0'' encoding=''utf-8''?>')
       OR strpos(raw,'<!')>0 OR strpos(substr(raw,3),'<?')>0 THEN
        RAISE EXCEPTION 'Invalid annex XML bytes' USING ERRCODE = '23514';
    END IF;
    doc := xmlparse(document raw);
    IF NOT xpath_exists('/DECLAR[count(*)=2 and *[1][self::DECLARHEAD] and *[2][self::DECLARBODY]]',doc)
       OR xpath_exists('/DECLAR/@* | /DECLAR/*/@* | /DECLAR/text() | /DECLAR/*/text()',doc) THEN
        RAISE EXCEPTION 'Invalid annex XML structure' USING ERRCODE = '23514';
    END IF;
    SELECT count(*), jsonb_object_agg(t.tag, CASE WHEN t.invalid THEN NULL ELSE t.val END)
    INTO n,head FROM XMLTABLE('/DECLAR/DECLARHEAD/*' PASSING doc
        COLUMNS tag text PATH 'name(.)', val text PATH 'string(.)',
                invalid boolean PATH 'boolean(*|@*) or boolean(namespace-uri(.))') t;
    office := head->>'C_STI_ORIG';
    stamp := head->>'D_FILL';
    IF n <> 14 OR (office ~ '^[0-9]{4}$') IS NOT TRUE
       OR (stamp ~ '^[0-9]{8}$') IS NOT TRUE
       OR ((head->>'C_DOC_CNT') ~ '^[1-9][0-9]{0,5}$') IS NOT TRUE
       OR to_date(stamp,'DDMMYYYY') < period_row.end_date
       OR to_char(to_date(stamp,'DDMMYYYY'),'DDMMYYYY') <> stamp
       OR head IS DISTINCT FROM jsonb_build_object(
            'TIN',org.edrpou,'C_DOC','J05','C_DOC_SUB',substr(code,4,3),'C_DOC_VER','11',
            'C_DOC_TYPE','0','C_DOC_CNT',head->>'C_DOC_CNT','C_STI_ORIG',office,
            'C_REG',left(office,2)::int::text,'C_RAJ',right(office,2)::int::text,
            'PERIOD_MONTH',period_row.month::text,'PERIOD_YEAR',period_row.year::text,'PERIOD_TYPE','1',
            'C_DOC_STAN',CASE mode WHEN 'original' THEN '1' WHEN 'new' THEN '2' ELSE '3' END,
            'D_FILL',stamp) THEN
        RAISE EXCEPTION 'Invalid annex transport header' USING ERRCODE = '23514';
    END IF;

    CASE report.kind
    WHEN 'd1' THEN
        allowed := ARRAY['5','6','7S','8','9','101','102','111S','112S','113S','12','13','14','15',
                         '16','17','18','20','21','22','23','24','25','26'];
        required := ARRAY['5','6','7S','8','101','102','112S','21','22','23','24','26'];
        marker := '25';
    WHEN 'd5' THEN
        allowed := ARRAY['5','6','7','8S','91S','92S','93S','101D','102D','11','12','13S','14S',
                         '15S','16S','17S','18D','20'];
        required := ARRAY['5','7','8S','92S','12','16S'];
        marker := '20';
    ELSE
        allowed := ARRAY['5','6S','7S','81S','82S','83S','9','10','11','121','122','131','132',
                         '133','14S','15D','16','17'];
        required := ARRAY['5','6S','7S','82S','9','10'];
        marker := '17';
    END CASE;

    -- One aggregate per physical row. Scalars have no ROWNUM. All numbered
    -- cells must use the annex-specific T1RXXXXG prefix and distinct tags.
    n := 0;
    FOR grp IN
        SELECT pos, count(*) AS cells, count(DISTINCT tag) AS tags,
            bool_or(invalid OR val IS NULL OR btrim(val)='' OR
                    CASE WHEN pos IS NULL THEN attrs<>0
                         ELSE attrs<>1 OR NOT starts_with(tag,'T1RXXXXG') END) AS bad,
            jsonb_object_agg(CASE WHEN pos IS NULL THEN tag ELSE substr(tag,9) END,val) AS data
        FROM XMLTABLE('/DECLAR/DECLARBODY/*' PASSING doc
            COLUMNS tag text PATH 'name(.)', pos text PATH '@ROWNUM', attrs int PATH 'count(@*)',
                    val text PATH 'string(.)', invalid boolean PATH 'boolean(*) or boolean(namespace-uri(.))') t
        GROUP BY pos ORDER BY pos::integer NULLS FIRST
    LOOP
        IF grp.bad OR grp.cells<>grp.tags THEN
            RAISE EXCEPTION 'Malformed annex cells' USING ERRCODE = '23514';
        END IF;
        IF grp.pos IS NULL THEN
            scalars := grp.data;
            CONTINUE;
        END IF;
        n := n+1;
        IF grp.pos<>n::text OR grp.data - allowed <> '{}'::jsonb OR NOT (grp.data ?& required)
           OR (mode='original' AND grp.data ? marker)
           OR (mode<>'original' AND (grp.data->>marker IS DISTINCT FROM (n%2)::text))
           OR (report.kind='d5' AND NOT (grp.data ?| ARRAY['101D','102D']))
           OR (report.kind='d6' AND (grp.data ? '14S')<>(grp.data ? '15D')) THEN
            RAISE EXCEPTION 'Unexpected annex row' USING ERRCODE = '23514';
        END IF;
        IF mode<>'original' THEN
            IF n%2=1 THEN
                pair := grp.data - marker;
            ELSIF pair = grp.data - marker OR (report.kind='d1' AND mode='correction' AND EXISTS (
                SELECT 1 FROM unnest(ARRAY['9','16','17','18','20']) col WHERE pair->col IS DISTINCT FROM grp.data->col
            )) THEN
                RAISE EXCEPTION 'Invalid row replacement' USING ERRCODE = '23514';
            END IF;
        END IF;
        IF report.kind='d1' THEN
            FOREACH field IN ARRAY ARRAY['16','17','18','20'] LOOP
                CONTINUE WHEN NOT (grp.data ? field);
                amount_key := money->>field;
                IF grp.data->>field !~ '^-?[0-9]+[.][0-9]{2}$' THEN
                    RAISE EXCEPTION 'Invalid D1 amount' USING ERRCODE = '23514';
                END IF;
                amount := (grp.data->>field)::numeric;
                totals := totals || jsonb_build_object(amount_key,
                    (coalesce((totals->>amount_key)::numeric,0)+amount)::text);
                physical := physical || jsonb_build_object('R01G'||field,totals->>amount_key);
                delta := delta || jsonb_build_object(amount_key,
                    (coalesce((delta->>amount_key)::numeric,0)
                      + CASE WHEN n%2=1 THEN -amount ELSE amount END)::text);
            END LOOP;
        END IF;
    END LOOP;
    IF n<>row_total OR scalars IS NULL
       OR (mode='original' AND meta->'totals' IS DISTINCT FROM totals)
       OR (mode<>'original' AND (meta->'physical_totals' IS DISTINCT FROM physical
                            OR meta->'signed_reconciliation' IS DISTINCT FROM delta))
       OR scalars - ARRAY['HZ','HZN','HZU','HZY','HZM','HNAME','HTIN','HTIN1','HDDGV','HNDGV',
                          'HFIL','HFILL','HKBOS','HBOS','HKBUH','HBUH'] IS DISTINCT FROM physical
       OR (report.kind='d6' AND scalars ?| ARRAY['HDDGV','HNDGV','HFIL'])
       OR NOT (scalars ?& ARRAY['HKBOS','HBOS'])
       OR (scalars ? 'HDDGV')<>(scalars ? 'HNDGV') OR (scalars ? 'HKBUH')<>(scalars ? 'HBUH')
       OR (scalars ? 'HTIN1') IS DISTINCT FROM coalesce(proof ? 'succession_evidence_sha256',false)
       OR (scalars ? 'HTIN1' AND (scalars->>'HTIN1' = org.edrpou OR scalars->>'HTIN1' !~ '^[0-9]{8}$'))
       OR (scalars->>'HZ') IS DISTINCT FROM (CASE WHEN mode='original' THEN '1' END)
       OR (scalars->>'HZN') IS DISTINCT FROM (CASE WHEN mode='new' THEN '1' END)
       OR (scalars->>'HZU') IS DISTINCT FROM (CASE WHEN mode='correction' THEN '1' END)
       OR scalars->>'HTIN' IS DISTINCT FROM org.edrpou OR scalars->>'HNAME' IS DISTINCT FROM org.name
       OR scalars->>'HZY' IS DISTINCT FROM period_row.year::text
       OR scalars->>'HZM' IS DISTINCT FROM period_row.month::text
       OR scalars->>'HFILL' IS DISTINCT FROM stamp THEN
        RAISE EXCEPTION 'Annex header, totals or row count mismatch' USING ERRCODE = '23514';
    END IF;
    RETURN NEW;
EXCEPTION
    WHEN data_exception THEN
        RAISE EXCEPTION 'Invalid internal annex data' USING ERRCODE = '23514';
END
$$
"""


def upgrade():
    op.create_table(
        "payroll_annex_archives",
        sa.Column("id", sa.Integer, sa.Identity(always=True), primary_key=True),
        sa.Column("company_id", sa.Integer, nullable=False),
        sa.Column("report_id", sa.Integer, nullable=False),
        sa.Column("actor_id", sa.Integer, sa.ForeignKey("users.id", ondelete="RESTRICT"), nullable=False),
        sa.Column("request_key", sa.String(120), nullable=False),
        sa.Column("request_sha256", sa.String(64), nullable=False),
        sa.Column("archive_sha256", sa.String(64), nullable=False),
        sa.Column("xml_sha256", sa.String(64), nullable=False),
        sa.Column("content", sa.LargeBinary, nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False,
                  server_default=sa.text("clock_timestamp()")),
        sa.ForeignKeyConstraint(
            ["company_id", "report_id"],
            ["payroll_regulatory_reports.company_id", "payroll_regulatory_reports.id"],
            name="fk_annex_archive_report", ondelete="RESTRICT",
        ),
        sa.UniqueConstraint("company_id", "request_key", name="uq_annex_archive_request"),
        sa.UniqueConstraint("company_id", "report_id", name="uq_annex_archive_report"),
        sa.CheckConstraint(
            "request_key COLLATE \"C\" ~ '^[A-Za-z0-9_.:-]{8,120}$'", name="ck_annex_archive_request",
        ),
        sa.CheckConstraint(
            "request_sha256 ~ '^[0-9a-f]{64}$' AND archive_sha256 ~ '^[0-9a-f]{64}$' "
            "AND xml_sha256 ~ '^[0-9a-f]{64}$'", name="ck_annex_archive_hashes",
        ),
        sa.CheckConstraint("octet_length(content) BETWEEN 1 AND 33554432", name="ck_annex_archive_size"),
    )
    # Bind to the installation schema, never to a future caller's search path.
    conn = op.get_bind()
    schema = conn.dialect.identifier_preparer.quote_identifier(conn.scalar(sa.text("SELECT current_schema()")))
    op.execute(_GUARD.replace("__SCHEMA__", schema))
    op.execute("""
        CREATE TRIGGER payroll_annex_archive_insert BEFORE INSERT ON payroll_annex_archives
        FOR EACH ROW EXECUTE FUNCTION erp_annex_archive_guard()
    """)
    op.execute("""
        CREATE TRIGGER payroll_annex_archive_immutable
        BEFORE UPDATE OR DELETE OR TRUNCATE ON payroll_annex_archives
        FOR EACH STATEMENT EXECUTE FUNCTION erp_annex_archive_guard()
    """)
    op.execute("REVOKE ALL ON FUNCTION erp_annex_archive_guard() FROM PUBLIC")
    op.execute("REVOKE ALL ON TABLE payroll_annex_archives FROM PUBLIC, erp_user")
    op.execute("REVOKE ALL ON SEQUENCE payroll_annex_archives_id_seq FROM PUBLIC, erp_user")
    op.execute("""
        GRANT SELECT, INSERT (company_id, report_id, actor_id, request_key, request_sha256,
                              archive_sha256, xml_sha256, content)
        ON TABLE payroll_annex_archives TO erp_user
    """)


def downgrade():
    op.execute("LOCK TABLE payroll_annex_archives IN ACCESS EXCLUSIVE MODE")
    op.execute("""
        DO $$ BEGIN
            IF EXISTS (SELECT 1 FROM payroll_annex_archives) THEN
                RAISE EXCEPTION 'Cannot remove annex archive history' USING ERRCODE = '23514';
            END IF;
        END $$
    """)
    op.drop_table("payroll_annex_archives")
    op.execute("DROP FUNCTION erp_annex_archive_guard()")

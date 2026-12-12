"""Cross-check retained internal 4DF reporting period and document type.

Revision ID: p13xmlmeta261212
Revises: p13rehire261212
"""
from alembic import op

revision = "p13xmlmeta261212"
down_revision = "p13rehire261212"
branch_labels = None
depends_on = None

VERIFY_XML_ENVELOPE = r"""
CREATE FUNCTION erp_regxml_require_period_type() RETURNS trigger
LANGUAGE plpgsql AS $$
DECLARE
    y integer;
    m integer;
    period_key text;
    wanted jsonb;
    got jsonb;
    scalar_count integer;
    raw_xml text;
    parsed xml;
    status_code text;
    marker text;
BEGIN
    SELECT p.year, p.month INTO STRICT y, m
      FROM payroll_periods p
     WHERE p.company_id = NEW.company_id AND p.id = NEW.payroll_period_id;
    period_key := y::text || '-' || lpad(m::text, 2, '0');
    CASE NEW.document_type
        WHEN 'original' THEN status_code := '1'; marker := 'HZ';
        WHEN 'new' THEN status_code := '2'; marker := 'HZN';
        WHEN 'correction' THEN status_code := '3'; marker := 'HZU';
        ELSE RAISE EXCEPTION 'Unsupported internal XML document type';
    END CASE;
    IF NEW.source_snapshot->>'reporting_month' IS DISTINCT FROM period_key
       OR NEW.source_snapshot#>>'{original_packet,income_month}' IS DISTINCT FROM period_key
       OR NEW.source_snapshot#>>'{original_packet,report_type}' IS DISTINCT FROM 'original'
       OR NEW.manifest#>>'{emitted_packet,income_month}' IS DISTINCT FROM period_key
       OR NEW.manifest#>>'{emitted_packet,report_type}' IS DISTINCT FROM NEW.document_type
       OR NEW.request->>'document_type' IS DISTINCT FROM NEW.document_type THEN
        RAISE EXCEPTION 'Internal XML period or document type differs from source metadata';
    END IF;
    raw_xml := convert_from(NEW.xml_bytes, 'UTF8');
    IF raw_xml ~* '<![[:space:]]*(DOCTYPE|ENTITY)' THEN
        RAISE EXCEPTION 'External declarations prohibited in retained XML';
    END IF;
    parsed := xmlparse(document raw_xml);
    IF NOT xpath_exists('/DECLAR[count(*)=2 and *[1][self::DECLARHEAD] and *[2][self::DECLARBODY]]', parsed) THEN
        RAISE EXCEPTION 'Invalid internal XML envelope sections';
    END IF;
    wanted := jsonb_build_object(
        'DECLARHEAD/C_DOC', 'J05', 'DECLARHEAD/C_DOC_SUB', '104', 'DECLARHEAD/C_DOC_VER', '11',
        'DECLARHEAD/C_DOC_STAN', status_code, 'DECLARHEAD/PERIOD_MONTH', m::text,
        'DECLARHEAD/PERIOD_YEAR', y::text, 'DECLARHEAD/PERIOD_TYPE', '1',
        'DECLARBODY/HZM', m::text, 'DECLARBODY/HZY', y::text, 'DECLARBODY/' || marker, '1');
    SELECT count(*), jsonb_object_agg(t.section_tag || '/' || t.cell_tag,
            CASE WHEN t.has_children OR t.has_attributes OR t.has_namespace THEN NULL ELSE t.cell_value END)
      INTO scalar_count, got
      FROM XMLTABLE('/DECLAR/*/*' PASSING parsed
            COLUMNS section_tag text PATH 'name(..)', cell_tag text PATH 'local-name(.)',
                    cell_value text PATH 'string(.)', has_children boolean PATH 'boolean(*)',
                    has_attributes boolean PATH 'boolean(@*)', has_namespace boolean PATH 'boolean(namespace-uri(.))') t
     WHERE t.cell_tag IN ('C_DOC','C_DOC_SUB','C_DOC_VER','C_DOC_STAN','PERIOD_MONTH',
                           'PERIOD_YEAR','PERIOD_TYPE','HZM','HZY','HZ','HZN','HZU');
    IF scalar_count <> 10 OR got IS DISTINCT FROM wanted THEN
        RAISE EXCEPTION 'Internal XML physical reporting month or document type mismatch';
    END IF;
    RETURN NEW;
END $$;
"""


def upgrade():
    op.execute(VERIFY_XML_ENVELOPE)
    op.execute("CREATE TRIGGER trg_regxml_period_type BEFORE INSERT ON payroll_regulatory_artifacts "
               "FOR EACH ROW EXECUTE FUNCTION erp_regxml_require_period_type()")


def downgrade():
    op.execute("DROP TRIGGER trg_regxml_period_type ON payroll_regulatory_artifacts")
    op.execute("DROP FUNCTION erp_regxml_require_period_type()")

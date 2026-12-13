"""Append-only company policy and independent mapping decisions.

These events document human review. They never write the statutory registry.
"""

from alembic import op


revision = "p13review261213"
down_revision = "p13mixed261213"
branch_labels = None
depends_on = None


_TABLE = """
CREATE TABLE public.payroll_mapping_review_events (
    id integer GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    company_id integer NOT NULL REFERENCES public.companies(id) ON DELETE RESTRICT,
    actor_id integer NOT NULL REFERENCES public.users(id) ON DELETE RESTRICT,
    request_key varchar(120) NOT NULL,
    request_fingerprint varchar(64) NOT NULL,
    kind varchar(16) NOT NULL,
    mode varchar(32) NOT NULL,
    policy_id integer,
    payload jsonb NOT NULL,
    created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    CONSTRAINT uq_mapping_review_company UNIQUE (company_id, id),
    CONSTRAINT uq_mapping_review_request UNIQUE (company_id, request_key),
    CONSTRAINT fk_mapping_review_policy FOREIGN KEY (company_id, policy_id)
        REFERENCES public.payroll_mapping_review_events(company_id, id) ON DELETE RESTRICT,
    CONSTRAINT ck_mapping_review_mode CHECK (
        kind IN ('policy', 'oral', 'written')
        AND mode IN ('written_only', 'oral_or_written')
        AND (kind <> 'policy' OR policy_id IS NULL)
        AND (kind <> 'oral' OR (mode = 'oral_or_written' AND policy_id IS NOT NULL))
    ),
    CONSTRAINT ck_mapping_review_request CHECK (
        length(btrim(request_key)) > 0 AND request_key = btrim(request_key)
        AND request_fingerprint ~ '^[0-9a-f]{64}$'
    ),
    CONSTRAINT ck_mapping_review_object CHECK (jsonb_typeof(payload) = 'object')
)
"""


_GUARD = r"""
CREATE FUNCTION public.erp_mapping_review_guard() RETURNS trigger
LANGUAGE plpgsql SET search_path = pg_catalog, public, pg_temp AS $$
DECLARE
    active_policy integer;
    active_mode text;
    p jsonb;
    k text;
BEGIN
    IF TG_OP <> 'INSERT' THEN
        RAISE EXCEPTION 'Mapping review history is append-only' USING ERRCODE = '23514';
    END IF;

    -- The policy lookup after the lock must see the preceding writer's commit.
    IF current_setting('transaction_isolation') NOT IN ('read committed','read uncommitted') THEN
        RAISE EXCEPTION 'Mapping reviews require a fresh statement snapshot' USING ERRCODE = '40001';
    END IF;
    PERFORM pg_advisory_xact_lock(132613, NEW.company_id);
    NEW.created_at := clock_timestamp();
    -- An identity can be allocated before a direct SQL writer acquires the lock.
    IF EXISTS (
        SELECT 1 FROM public.payroll_mapping_review_events
        WHERE company_id = NEW.company_id AND id >= NEW.id
    ) THEN
        RAISE EXCEPTION 'Retry mapping review in event order' USING ERRCODE = '40001';
    END IF;

    IF NOT EXISTS (
        SELECT 1 FROM public.user_company_roles ur
        JOIN public.users u ON u.id = ur.user_id
        JOIN public.companies c ON c.id = ur.company_id
        JOIN public.role_permissions rp ON rp.role_id = ur.role_id
        JOIN public.permissions perm ON perm.id = rp.permission_id
        WHERE ur.user_id = NEW.actor_id AND ur.company_id = NEW.company_id
          AND ur.is_active AND u.is_active AND c.is_active
          AND perm.name = CASE WHEN NEW.kind = 'policy'
                               THEN 'companies.update' ELSE 'employees.manage' END
    ) THEN
        RAISE EXCEPTION 'Inactive or unauthorized review actor' USING ERRCODE = '42501';
    END IF;

    p := NEW.payload;
    IF jsonb_typeof(p) IS DISTINCT FROM 'object'
       OR jsonb_typeof(p->'reason') IS DISTINCT FROM 'string'
       OR p->>'reason' !~ '\S' THEN
        RAISE EXCEPTION 'Review reason required' USING ERRCODE = '23514';
    END IF;
    IF NEW.kind = 'policy' THEN
        IF (p - 'reason') <> '{}'::jsonb THEN
            RAISE EXCEPTION 'Unexpected policy attributes' USING ERRCODE = '23514';
        END IF;
        RETURN NEW;
    END IF;

    SELECT id, mode INTO active_policy, active_mode
    FROM public.payroll_mapping_review_events
    WHERE company_id = NEW.company_id AND kind = 'policy'
    ORDER BY id DESC LIMIT 1;
    IF NEW.policy_id IS DISTINCT FROM active_policy
       OR NEW.mode IS DISTINCT FROM coalesce(active_mode, 'written_only') THEN
        RAISE EXCEPTION 'Review policy is no longer current' USING ERRCODE = '23514';
    END IF;

    IF public.erp_psp_keys(p, ARRAY[
        'manifest_sha256', 'reviewed_commit', 'reviewer_name', 'reviewer_ref',
        'role', 'competence_ref', 'authority_ref', 'independence_confirmed',
        'review_date', 'income_months', 'decision', 'field_ids', 'reason',
        'applicable_from', 'applicable_through', 'signed_decision_sha256',
        'personal_attestation'
    ]) IS DISTINCT FROM true
       OR p->'independence_confirmed' IS DISTINCT FROM 'true'::jsonb
       OR p->'personal_attestation' IS DISTINCT FROM 'true'::jsonb
       OR (p->>'decision' IN ('approve', 'reject')) IS DISTINCT FROM true THEN
        RAISE EXCEPTION 'Missing review decision or attestation' USING ERRCODE = '23514';
    END IF;

    FOREACH k IN ARRAY ARRAY[
        'reviewer_name', 'reviewer_ref', 'role', 'competence_ref', 'authority_ref',
        'reviewed_commit', 'manifest_sha256'
    ] LOOP
        IF jsonb_typeof(p->k) <> 'string' OR p->>k !~ '\S' THEN
            RAISE EXCEPTION 'Review metadata incomplete' USING ERRCODE = '23514';
        END IF;
    END LOOP;

    IF p->>'manifest_sha256' !~ '^[a-f0-9]{64}$'
       OR p->>'reviewed_commit' !~ '^[a-f0-9]{40}$'
       OR (NEW.kind = 'oral' AND p->'signed_decision_sha256' <> 'null'::jsonb)
       OR (NEW.kind = 'written' AND (
            jsonb_typeof(p->'signed_decision_sha256') <> 'string'
            OR p->>'signed_decision_sha256' !~ '^[a-f0-9]{64}$'
       )) THEN
        RAISE EXCEPTION 'Invalid evidence for review method' USING ERRCODE = '23514';
    END IF;

    FOREACH k IN ARRAY ARRAY['review_date', 'applicable_from', 'applicable_through'] LOOP
        CONTINUE WHEN k = 'applicable_through' AND p->k = 'null'::jsonb;
        IF jsonb_typeof(p->k) <> 'string' OR p->>k !~ '^[0-9]{4}-[0-9]{2}-[0-9]{2}$' THEN
            RAISE EXCEPTION 'Invalid review date format' USING ERRCODE = '23514';
        END IF;
    END LOOP;
    IF (p->>'review_date')::date > (NEW.created_at AT TIME ZONE 'Europe/Kyiv')::date
       OR (p->>'applicable_from')::date > coalesce((p->>'applicable_through')::date, 'infinity'::date) THEN
        RAISE EXCEPTION 'Invalid review date or interval' USING ERRCODE = '23514';
    END IF;

    FOREACH k IN ARRAY ARRAY['income_months', 'field_ids'] LOOP
        IF jsonb_typeof(p->k) <> 'array' THEN
            RAISE EXCEPTION 'Missing review scope' USING ERRCODE = '23514';
        END IF;
        IF jsonb_array_length(p->k) = 0
           OR jsonb_array_length(p->k) <> (
               SELECT count(DISTINCT value) FROM jsonb_array_elements(p->k)
           ) THEN
            RAISE EXCEPTION 'Empty or duplicate review scope' USING ERRCODE = '23514';
        END IF;
    END LOOP;
    IF EXISTS (
        SELECT 1 FROM jsonb_array_elements_text(p->'income_months') m
        WHERE m IS NULL OR m !~ '^[0-9]{4}-(0[1-9]|1[0-2])$' OR m LIKE '0000-%'
    ) OR EXISTS (
        SELECT 1 FROM jsonb_array_elements_text(p->'field_ids') f
        WHERE f IS NULL OR f !~ '^(d1|4df|d5|d6):(header|rows|totals|section_ii|section_iii):[A-Z0-9]+$'
    ) THEN
        RAISE EXCEPTION 'Invalid month or mapping identifier' USING ERRCODE = '23514';
    END IF;
    RETURN NEW;
EXCEPTION
    WHEN datetime_field_overflow OR invalid_datetime_format THEN
        RAISE EXCEPTION 'Invalid calendar date' USING ERRCODE = '23514';
END
$$
"""


def upgrade():
    op.execute(_TABLE)
    op.execute(_GUARD)
    op.execute("""
        CREATE TRIGGER mapping_review_insert
        BEFORE INSERT ON public.payroll_mapping_review_events
        FOR EACH ROW EXECUTE FUNCTION public.erp_mapping_review_guard()
    """)
    op.execute("""
        CREATE TRIGGER mapping_review_immutable
        BEFORE UPDATE OR DELETE OR TRUNCATE ON public.payroll_mapping_review_events
        FOR EACH STATEMENT EXECUTE FUNCTION public.erp_mapping_review_guard()
    """)
    op.execute("REVOKE ALL ON FUNCTION public.erp_mapping_review_guard() FROM PUBLIC")
    op.execute("REVOKE ALL ON TABLE public.payroll_mapping_review_events FROM PUBLIC, erp_user")
    op.execute("""
        REVOKE ALL ON SEQUENCE public.payroll_mapping_review_events_id_seq
        FROM PUBLIC, erp_user
    """)
    # Identity and timestamp are server-owned. Identity requires no sequence ACL.
    op.execute("""
        GRANT SELECT, INSERT (company_id, actor_id, request_key, request_fingerprint,
                              kind, mode, policy_id, payload)
        ON TABLE public.payroll_mapping_review_events TO erp_user
    """)


def downgrade():
    op.execute("LOCK TABLE public.payroll_mapping_review_events IN ACCESS EXCLUSIVE MODE")
    op.execute("""
        DO $$ BEGIN
            IF EXISTS (SELECT 1 FROM public.payroll_mapping_review_events) THEN
                RAISE EXCEPTION 'Cannot remove mapping review history' USING ERRCODE = '23514';
            END IF;
        END $$
    """)
    op.execute("DROP TABLE public.payroll_mapping_review_events")
    op.execute("DROP FUNCTION public.erp_mapping_review_guard()")

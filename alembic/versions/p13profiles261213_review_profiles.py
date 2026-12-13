"""Review profiles and an independent product journal. No user is enrolled."""

from alembic import op


revision = "p13profiles261213"
down_revision = "p13review261213"
branch_labels = None
depends_on = None

# The migration owns only these role templates and their four permissions.
# Its SQL never links a user to a profile.
_PROFILES = """
    VALUES ('p13_review_manager',  'mapping_review.policy'),
           ('p13_review_observer', 'mapping_review.read'),
           ('p13_review_oral',     'mapping_review.read'),
           ('p13_review_oral',     'mapping_review.oral'),
           ('p13_review_written',  'mapping_review.read'),
           ('p13_review_written',  'mapping_review.written')
"""

_LOCK_PROFILES = """
    LOCK TABLE public.roles, public.permissions, public.role_permissions,
               public.user_roles, public.user_company_roles
    IN SHARE ROW EXCLUSIVE MODE
"""

# The original company guard still enforces companies.update or employees.manage
# and the written-only initial mode. This second check requires a company grant.
_COMPANY_PROFILE = """
CREATE FUNCTION public.erp_mapping_review_profile() RETURNS trigger
LANGUAGE plpgsql SET search_path = pg_catalog, public, pg_temp AS $$
BEGIN
    IF NOT EXISTS (
        SELECT 1 FROM public.user_company_roles ur
        JOIN public.users u ON u.id = ur.user_id
        JOIN public.companies c ON c.id = ur.company_id
        JOIN public.role_permissions rp ON rp.role_id = ur.role_id
        JOIN public.permissions perm ON perm.id = rp.permission_id
        WHERE ur.user_id = NEW.actor_id AND ur.company_id = NEW.company_id
          AND u.is_active AND c.is_active AND ur.is_active
          AND perm.name IN ('mapping_review.' || NEW.kind, 'mapping_review.read')
        HAVING bool_or(perm.name = 'mapping_review.' || NEW.kind)
           AND (NEW.kind = 'policy' OR bool_or(perm.name = 'mapping_review.read'))
    ) THEN
        RAISE EXCEPTION 'Missing company review right' USING ERRCODE = '42501';
    END IF;
    RETURN NEW;
END
$$
"""


_TABLE = """
CREATE TABLE public.payroll_product_review_events (
    id integer GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    actor_id integer NOT NULL REFERENCES public.users(id) ON DELETE RESTRICT,
    request_key varchar(120) NOT NULL,
    request_fingerprint varchar(64) NOT NULL,
    kind varchar(16) NOT NULL,
    mode varchar(32) NOT NULL,
    policy_id integer,
    payload jsonb NOT NULL,
    created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    CONSTRAINT uq_product_review_request UNIQUE (request_key),
    CONSTRAINT fk_product_review_policy FOREIGN KEY (policy_id)
        REFERENCES public.payroll_product_review_events(id) ON DELETE RESTRICT,
    CONSTRAINT ck_product_review_mode CHECK (
        kind IN ('policy', 'oral', 'written')
        AND mode IN ('written_only', 'oral_or_written')
        AND (kind <> 'policy' OR policy_id IS NULL)
        AND (kind <> 'oral' OR mode = 'oral_or_written')
    ),
    CONSTRAINT ck_product_review_request CHECK (
        length(btrim(request_key)) > 0 AND request_key = btrim(request_key)
        AND request_fingerprint ~ '^[0-9a-f]{64}$'
    ),
    CONSTRAINT ck_product_review_object CHECK (jsonb_typeof(payload) = 'object')
)
"""


_GUARD = r"""
CREATE FUNCTION public.erp_product_review_guard() RETURNS trigger
LANGUAGE plpgsql SET search_path = pg_catalog, public, pg_temp AS $$
DECLARE
    active_policy integer;
    active_mode text;
    p jsonb;
    k text;
BEGIN
    IF TG_OP <> 'INSERT' THEN
        RAISE EXCEPTION 'Product review history is append-only' USING ERRCODE = '23514';
    END IF;

    -- The policy lookup after the lock must see the preceding writer's commit.
    IF current_setting('transaction_isolation') NOT IN ('read committed','read uncommitted') THEN
        RAISE EXCEPTION 'Product reviews require a fresh statement snapshot' USING ERRCODE = '40001';
    END IF;
    PERFORM pg_advisory_xact_lock(132614, 0);
    NEW.created_at := clock_timestamp();
    -- An identity can be allocated before a direct SQL writer acquires the lock.
    IF EXISTS (
        SELECT 1 FROM public.payroll_product_review_events
        WHERE id >= NEW.id
    ) THEN
        RAISE EXCEPTION 'Retry mapping review in event order' USING ERRCODE = '40001';
    END IF;

    IF NOT EXISTS (
        SELECT 1 FROM public.user_roles ur
        JOIN public.users u ON u.id = ur.user_id
        JOIN public.role_permissions rp ON rp.role_id = ur.role_id
        JOIN public.permissions perm ON perm.id = rp.permission_id
        WHERE ur.user_id = NEW.actor_id AND u.is_active
          AND perm.name IN ('mapping_review.' || NEW.kind, 'mapping_review.read')
        HAVING bool_or(perm.name = 'mapping_review.' || NEW.kind)
           AND (NEW.kind = 'policy' OR bool_or(perm.name = 'mapping_review.read'))
    ) THEN
        RAISE EXCEPTION 'Missing global review right' USING ERRCODE = '42501';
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
    FROM public.payroll_product_review_events
    WHERE kind = 'policy'
    ORDER BY id DESC LIMIT 1;
    IF NEW.policy_id IS DISTINCT FROM active_policy
       OR NEW.mode IS DISTINCT FROM coalesce(active_mode, 'oral_or_written') THEN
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


_PROFILE_CHANGES = """
CREATE TABLE public.payroll_review_profile_changes (
    id integer GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    company_id integer REFERENCES public.companies(id) ON DELETE RESTRICT,
    actor_id integer NOT NULL REFERENCES public.users(id) ON DELETE RESTRICT,
    target_id integer NOT NULL REFERENCES public.users(id) ON DELETE RESTRICT,
    before_profiles jsonb NOT NULL,
    after_profiles jsonb NOT NULL,
    reason varchar(500) NOT NULL,
    created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    CONSTRAINT ck_review_profile_change_actor CHECK (actor_id <> target_id),
    CONSTRAINT ck_review_profile_change_reason CHECK (
        length(regexp_replace(reason, '^\\s+|\\s+$', '', 'g')) BETWEEN 3 AND 500
    ),
    CONSTRAINT ck_review_profile_change_sets CHECK (
        jsonb_typeof(before_profiles) = 'array' AND jsonb_typeof(after_profiles) = 'array'
        AND NOT (before_profiles @> after_profiles AND after_profiles @> before_profiles)
    )
)
"""

_PROFILE_CHANGE_GUARD = """
CREATE FUNCTION public.erp_review_profile_change_guard() RETURNS trigger
LANGUAGE plpgsql SET search_path = pg_catalog, public, pg_temp AS $$
DECLARE
    allowed boolean;
    profile_set jsonb;
BEGIN
    IF TG_OP <> 'INSERT' THEN
        RAISE EXCEPTION 'Profile change history is append-only' USING ERRCODE = '23514';
    END IF;
    NEW.created_at := clock_timestamp();
    -- Never combine rights across product and company scopes.
    IF NEW.company_id IS NULL THEN
        SELECT count(DISTINCT p.name) = 3 INTO allowed
        FROM public.user_roles ur
        JOIN public.users u ON u.id = ur.user_id
        JOIN public.role_permissions rp ON rp.role_id = ur.role_id
        JOIN public.permissions p ON p.id = rp.permission_id
        WHERE ur.user_id = NEW.actor_id AND u.is_active
          AND p.name IN ('users.update', 'users.read', 'mapping_review.policy');
    ELSE
        SELECT count(DISTINCT p.name) = 4 INTO allowed
        FROM public.user_company_roles ur
        JOIN public.users u ON u.id = ur.user_id
        JOIN public.companies c ON c.id = ur.company_id
        JOIN public.role_permissions rp ON rp.role_id = ur.role_id
        JOIN public.permissions p ON p.id = rp.permission_id
        WHERE ur.user_id = NEW.actor_id AND ur.company_id = NEW.company_id
          AND ur.is_active AND u.is_active AND c.is_active
          AND p.name IN ('users.update', 'users.read', 'mapping_review.policy', 'companies.update');
    END IF;
    IF allowed IS NOT TRUE THEN
        RAISE EXCEPTION 'Missing review profile administration rights' USING ERRCODE = '42501';
    END IF;
    FOREACH profile_set IN ARRAY ARRAY[NEW.before_profiles, NEW.after_profiles] LOOP
        IF jsonb_typeof(profile_set) IS DISTINCT FROM 'array' THEN
            RAISE EXCEPTION 'Profile array required' USING ERRCODE = '23514';
        END IF;
        IF jsonb_array_length(profile_set) > 4 OR
           jsonb_array_length(profile_set) <> (
               SELECT count(DISTINCT value) FROM jsonb_array_elements(profile_set)
           ) OR EXISTS (
               SELECT 1 FROM jsonb_array_elements_text(profile_set) AS items(code)
               WHERE code IS NULL OR code NOT IN ('manager','observer','oral','written')
           ) THEN
            RAISE EXCEPTION 'Unknown or duplicate profile' USING ERRCODE = '23514';
        END IF;
    END LOOP;
    RETURN NEW;
END
$$
"""


def _seed_profiles():
    op.execute(_LOCK_PROFILES)
    op.execute(f"""
        DO $$ BEGIN
            IF EXISTS (
                WITH expected(role_name, permission_name) AS ({_PROFILES})
                SELECT 1 FROM expected e
                WHERE EXISTS (SELECT 1 FROM public.roles r WHERE r.name = e.role_name)
                   OR EXISTS (SELECT 1 FROM public.permissions p WHERE p.name = e.permission_name)
            ) THEN
                RAISE EXCEPTION 'Review profile or permission already exists' USING ERRCODE = '23505';
            END IF;
        END $$
    """)
    op.execute(f"""
        WITH expected(role_name, permission_name) AS ({_PROFILES})
        INSERT INTO public.roles(name) SELECT DISTINCT role_name FROM expected
    """)
    op.execute(f"""
        WITH expected(role_name, permission_name) AS ({_PROFILES})
        INSERT INTO public.permissions(name) SELECT DISTINCT permission_name FROM expected
    """)
    op.execute(f"""
        WITH expected(role_name, permission_name) AS ({_PROFILES})
        INSERT INTO public.role_permissions(role_id, permission_id)
        SELECT r.id, p.id FROM expected e
        JOIN public.roles r ON r.name = e.role_name
        JOIN public.permissions p ON p.name = e.permission_name
    """)


def _remove_unused_profiles():
    op.execute(_LOCK_PROFILES)
    # Reject assignments, including inactive company grants. Reject template
    # drift in either direction and any other role using a review permission.
    op.execute(f"""
        DO $$ BEGIN
            IF EXISTS (
                WITH expected(role_name, permission_name) AS ({_PROFILES})
                SELECT 1 FROM public.roles r
                WHERE r.name IN (SELECT role_name FROM expected)
                  AND (EXISTS (SELECT 1 FROM public.user_roles ur WHERE ur.role_id = r.id)
                       OR EXISTS (SELECT 1 FROM public.user_company_roles cr WHERE cr.role_id = r.id))
            ) THEN
                RAISE EXCEPTION 'Cannot remove assigned review profiles' USING ERRCODE = '23514';
            END IF;
            IF EXISTS (
                WITH expected(role_name, permission_name) AS ({_PROFILES}),
                actual AS (
                    SELECT r.name AS role_name, p.name AS permission_name
                    FROM public.role_permissions rp
                    JOIN public.roles r ON r.id = rp.role_id
                    JOIN public.permissions p ON p.id = rp.permission_id
                    WHERE r.name IN (SELECT role_name FROM expected)
                       OR p.name IN (SELECT permission_name FROM expected)
                )
                SELECT 1 FROM expected e FULL JOIN actual a USING (role_name, permission_name)
                WHERE e.role_name IS NULL OR a.role_name IS NULL
            ) THEN
                RAISE EXCEPTION 'Cannot remove modified review profiles' USING ERRCODE = '23514';
            END IF;
        END $$
    """)
    op.execute(f"""
        WITH expected(role_name, permission_name) AS ({_PROFILES})
        DELETE FROM public.role_permissions rp USING public.roles r, public.permissions p, expected e
        WHERE rp.role_id = r.id AND r.name = e.role_name
          AND rp.permission_id = p.id AND p.name = e.permission_name
    """)
    op.execute(f"""
        WITH expected(role_name, permission_name) AS ({_PROFILES})
        DELETE FROM public.roles WHERE name IN (SELECT role_name FROM expected)
    """)
    op.execute(f"""
        WITH expected(role_name, permission_name) AS ({_PROFILES})
        DELETE FROM public.permissions WHERE name IN (SELECT permission_name FROM expected)
    """)


def upgrade():
    op.execute("LOCK TABLE public.payroll_mapping_review_events IN SHARE ROW EXCLUSIVE MODE")
    _seed_profiles()
    op.execute(_COMPANY_PROFILE)
    op.execute("""
        CREATE TRIGGER mapping_review_profile
        BEFORE INSERT ON public.payroll_mapping_review_events
        FOR EACH ROW EXECUTE FUNCTION public.erp_mapping_review_profile()
    """)
    op.execute("REVOKE ALL ON FUNCTION public.erp_mapping_review_profile() FROM PUBLIC")
    op.execute(_TABLE)
    op.execute(_GUARD)
    op.execute("""
        CREATE TRIGGER product_review_insert
        BEFORE INSERT ON public.payroll_product_review_events
        FOR EACH ROW EXECUTE FUNCTION public.erp_product_review_guard()
    """)
    op.execute("""
        CREATE TRIGGER product_review_immutable
        BEFORE UPDATE OR DELETE OR TRUNCATE ON public.payroll_product_review_events
        FOR EACH STATEMENT EXECUTE FUNCTION public.erp_product_review_guard()
    """)
    op.execute("REVOKE ALL ON FUNCTION public.erp_product_review_guard() FROM PUBLIC")
    op.execute("REVOKE ALL ON TABLE public.payroll_product_review_events FROM PUBLIC, erp_user")
    op.execute("""
        REVOKE ALL ON SEQUENCE public.payroll_product_review_events_id_seq
        FROM PUBLIC, erp_user
    """)
    # Identity and timestamp are server-owned. Identity requires no sequence ACL.
    op.execute("""
        GRANT SELECT, INSERT (actor_id, request_key, request_fingerprint,
                              kind, mode, policy_id, payload)
        ON TABLE public.payroll_product_review_events TO erp_user
    """)
    op.execute(_PROFILE_CHANGES)
    op.execute(_PROFILE_CHANGE_GUARD)
    op.execute("""
        CREATE TRIGGER review_profile_change_insert
        BEFORE INSERT ON public.payroll_review_profile_changes
        FOR EACH ROW EXECUTE FUNCTION public.erp_review_profile_change_guard()
    """)
    op.execute("""
        CREATE TRIGGER review_profile_change_immutable
        BEFORE UPDATE OR DELETE OR TRUNCATE ON public.payroll_review_profile_changes
        FOR EACH STATEMENT EXECUTE FUNCTION public.erp_review_profile_change_guard()
    """)
    op.execute("REVOKE ALL ON FUNCTION public.erp_review_profile_change_guard() FROM PUBLIC")
    op.execute("REVOKE ALL ON TABLE public.payroll_review_profile_changes FROM PUBLIC, erp_user")
    op.execute("REVOKE ALL ON SEQUENCE public.payroll_review_profile_changes_id_seq FROM PUBLIC, erp_user")
    op.execute("""
        GRANT SELECT, INSERT (company_id, actor_id, target_id, before_profiles, after_profiles, reason)
        ON TABLE public.payroll_review_profile_changes TO erp_user
    """)


def downgrade():
    op.execute("LOCK TABLE public.payroll_mapping_review_events, "
               "public.payroll_product_review_events, "
               "public.payroll_review_profile_changes IN ACCESS EXCLUSIVE MODE")
    op.execute("""
        DO $$ BEGIN
            IF EXISTS (SELECT 1 FROM public.payroll_product_review_events)
               OR EXISTS (SELECT 1 FROM public.payroll_review_profile_changes) THEN
                RAISE EXCEPTION 'Cannot remove mapping review history' USING ERRCODE = '23514';
            END IF;
        END $$
    """)
    _remove_unused_profiles()
    op.execute("DROP TABLE public.payroll_review_profile_changes")
    op.execute("DROP FUNCTION public.erp_review_profile_change_guard()")
    op.execute("DROP TRIGGER mapping_review_profile ON public.payroll_mapping_review_events")
    op.execute("DROP FUNCTION public.erp_mapping_review_profile()")
    op.execute("DROP TABLE public.payroll_product_review_events")
    op.execute("DROP FUNCTION public.erp_product_review_guard()")

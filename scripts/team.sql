-- Included by first_db.sql, in the same transaction, for a verified empty Office only.
-- The web login is never a member of this role. No functions here run as bootstrap.
CREATE ROLE erp_team_worker NOLOGIN NOINHERIT NOSUPERUSER NOCREATEDB NOCREATEROLE NOBYPASSRLS;
CREATE SCHEMA erp_team AUTHORIZATION erp_team_worker;
REVOKE ALL ON SCHEMA erp_team FROM PUBLIC;
GRANT USAGE ON SCHEMA erp_team TO erp_user, erp_installer;
GRANT REFERENCES ON public.users, public.roles, public.companies TO erp_team_worker;
GRANT SELECT ON public.user_company_roles, public.user_companies, public.roles, public.permissions,
    public.role_permissions, public.user_roles TO erp_team_worker;
GRANT SELECT (id, is_active) ON public.companies TO erp_team_worker;
GRANT SELECT (id, email, password_hash, is_active) ON public.users TO erp_team_worker;
GRANT INSERT (email, password_hash, first_name, last_name, is_active, created_at),
    UPDATE (is_active, password_hash) ON public.users TO erp_team_worker;
GRANT USAGE ON SEQUENCE public.users_id_seq TO erp_team_worker;
GRANT INSERT ON public.user_companies, public.user_company_roles TO erp_team_worker;
GRANT UPDATE (is_active, assigned_at) ON public.user_company_roles TO erp_team_worker;
SET LOCAL ROLE erp_team_worker;
SET LOCAL search_path = pg_catalog, pg_temp;

-- Provisioned once alongside the owner. Permission drift fails closed.
CREATE TABLE erp_team.profiles (
    role_id integer PRIMARY KEY REFERENCES public.roles,
    name text NOT NULL UNIQUE CHECK (name IN ('director','accountant','manager','seller')),
    permissions text[] NOT NULL CHECK (permissions @> ARRAY['companies.read'])
);
CREATE TABLE erp_team.members (
    user_id integer PRIMARY KEY REFERENCES public.users,
    company_id integer NOT NULL REFERENCES public.companies,
    role_id integer NOT NULL REFERENCES erp_team.profiles,
    status text NOT NULL CHECK (status IN ('pending','active','blocked')),
    version bigint NOT NULL DEFAULT 1 CHECK (version > 0),
    code_digest text UNIQUE CHECK (code_digest ~ '^[0-9a-f]{64}$'),
    expires_at timestamptz,
    CHECK ((status = 'pending') = (code_digest IS NOT NULL)),
    CHECK ((status = 'pending') = (expires_at IS NOT NULL))
);
CREATE TABLE erp_team.events (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    company_id integer NOT NULL REFERENCES public.companies,
    actor_id integer NOT NULL REFERENCES public.users,
    user_id integer NOT NULL REFERENCES erp_team.members,
    action text NOT NULL CHECK (action IN ('invite','block','role','reissue','activate')),
    role_id integer NOT NULL REFERENCES erp_team.profiles,
    created_at timestamptz NOT NULL DEFAULT clock_timestamp()
);
GRANT INSERT ON erp_team.profiles TO erp_installer;
GRANT SELECT ON erp_team.profiles, erp_team.events TO erp_user;
GRANT SELECT (user_id,company_id,role_id,status,expires_at,version) ON erp_team.members TO erp_user;

CREATE FUNCTION erp_team.safe_role(rid integer)
RETURNS boolean LANGUAGE sql STABLE SET search_path = pg_catalog, pg_temp AS $$
    SELECT EXISTS (
        SELECT FROM erp_team.profiles p JOIN public.roles r ON r.id=p.role_id AND r.name=p.name
        WHERE p.role_id=rid AND p.permissions=ARRAY(
            SELECT x.name::text FROM public.role_permissions rp JOIN public.permissions x ON x.id=rp.permission_id
            WHERE rp.role_id=rid ORDER BY x.name COLLATE "C")
        AND NOT EXISTS (SELECT FROM unnest(p.permissions) AS v
            WHERE v LIKE 'users.%' OR v LIKE 'companies.%' AND v <> 'companies.read'))
$$;

-- Authentication checks active membership as well as the password seen by the login handler.
-- Version 0 belongs only to the initial admin. A changed role, block or reissue retires old JWTs.
CREATE FUNCTION erp_team.session_version(uid integer, checked_hash text)
RETURNS bigint LANGUAGE sql STABLE SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $$
    SELECT CASE
        WHEN m.user_id IS NULL AND r.name='admin' THEN 0
        WHEN m.company_id=c.id AND m.status='active' AND m.role_id=r.id AND erp_team.safe_role(r.id)
            THEN m.version
    END
    FROM public.users u
    JOIN public.user_companies uc ON uc.user_id=u.id
    JOIN public.companies c ON c.id=uc.company_id
    JOIN public.user_company_roles cr ON cr.user_id=u.id AND cr.company_id=c.id AND cr.is_active
    JOIN public.roles r ON r.id=cr.role_id
    LEFT JOIN erp_team.members m ON m.user_id=u.id
    WHERE u.id=uid AND u.is_active AND c.is_active
      AND (checked_hash IS NULL OR checked_hash=u.password_hash)
      AND NOT EXISTS (SELECT FROM public.companies WHERE id<>c.id)
      AND NOT EXISTS (SELECT FROM public.user_roles WHERE user_id=uid)
      AND NOT EXISTS (SELECT FROM public.user_company_roles
                      WHERE user_id=uid AND is_active AND role_id<>r.id)
$$;

CREATE FUNCTION erp_team.admin_access(cid integer, actor integer)
RETURNS boolean LANGUAGE sql STABLE SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $$
    SELECT actor::text IS NOT DISTINCT FROM current_setting('erp.actor_id',true)
        AND erp_team.session_version(actor,NULL)=0
        AND EXISTS (
            SELECT FROM public.user_company_roles cr
            JOIN public.role_permissions rp USING (role_id)
            JOIN public.permissions p ON p.id=rp.permission_id
            WHERE cr.company_id=cid AND cr.user_id=actor AND cr.is_active AND p.name='users.create')
$$;

-- Serialize changes on the member. Authorization and writes use a single transaction.
CREATE FUNCTION erp_team.change(cid integer, actor integer, operation text, uid integer, profile text,
                                mail text, first_label text, last_label text, digest text)
RETURNS integer LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $$
DECLARE
    rid integer;
    prev text;
    state text;
    expiry timestamptz;
BEGIN
    IF erp_team.admin_access(cid,actor) IS NOT TRUE OR operation IS NULL
       OR operation NOT IN ('invite','block','role','reissue') THEN RETURN NULL; END IF;
    IF operation IN ('invite','reissue') THEN
        IF digest IS NULL THEN RETURN NULL; END IF;
        expiry := clock_timestamp() + interval '24 hours';
    ELSE
        digest := NULL;
    END IF;
    IF operation='invite' THEN
        IF uid IS NOT NULL OR mail IS NULL OR mail<>lower(mail) OR length(mail)>255
           OR EXISTS (SELECT FROM public.users WHERE lower(email)=mail) THEN RETURN NULL; END IF;
        INSERT INTO public.users (email,first_name,last_name,password_hash,is_active,created_at)
        VALUES (mail,first_label,last_label,'!',false,clock_timestamp() AT TIME ZONE 'UTC')
        ON CONFLICT (email) DO NOTHING RETURNING id INTO uid;
        IF uid IS NULL THEN RETURN NULL; END IF;
    ELSE
        SELECT role_id,status INTO rid,prev FROM erp_team.members
        WHERE user_id=uid AND company_id=cid FOR UPDATE;
        IF NOT FOUND OR uid=actor OR (operation='block' AND prev='blocked')
           OR (operation='role' AND prev<>'active') THEN RETURN NULL; END IF;
    END IF;
    IF operation IN ('invite','role') THEN
        SELECT role_id INTO rid FROM erp_team.profiles WHERE name=profile;
        IF erp_team.safe_role(rid) IS NOT TRUE THEN RAISE EXCEPTION 'Invalid team role'; END IF;
    END IF;
    IF operation='invite' THEN
        INSERT INTO erp_team.members (company_id,user_id,role_id,status,code_digest,expires_at)
        VALUES (cid,uid,rid,'pending',digest,expiry);
    ELSE
        IF operation='role' THEN
            IF erp_team.session_version(uid,NULL) IS NULL THEN RETURN NULL; END IF;
            state := 'active';
        ELSE
            state := CASE WHEN operation='block' THEN 'blocked' ELSE 'pending' END;
            UPDATE public.users SET is_active=false,password_hash='!' WHERE id=uid;
        END IF;
        UPDATE public.user_company_roles SET is_active=false
        WHERE user_id=uid AND company_id=cid AND is_active;
        IF state='active' THEN
            INSERT INTO public.user_company_roles (user_id,company_id,role_id,is_active,assigned_at)
            VALUES (uid,cid,rid,true,clock_timestamp() AT TIME ZONE 'UTC')
            ON CONFLICT (user_id,company_id,role_id)
            DO UPDATE SET is_active=true,assigned_at=excluded.assigned_at;
        END IF;
        UPDATE erp_team.members SET status=state,role_id=rid,code_digest=digest,
            expires_at=expiry,version=version+1 WHERE user_id=uid;
    END IF;
    INSERT INTO erp_team.events (company_id,actor_id,user_id,action,role_id) VALUES (cid,actor,uid,operation,rid);
    RETURN uid;
END $$;

CREATE FUNCTION erp_team.activate(mail text, digest text, credential text)
RETURNS boolean LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $$
DECLARE
    rec erp_team.members%ROWTYPE;
BEGIN
    SELECT m.* INTO rec FROM erp_team.members m
    JOIN public.users u ON u.id=m.user_id AND NOT u.is_active AND u.email=mail
    JOIN public.companies c ON c.id=m.company_id AND c.is_active
    WHERE m.code_digest=digest AND m.status='pending'
      AND NOT EXISTS (SELECT FROM public.companies WHERE id<>c.id) FOR UPDATE OF m;
    IF NOT FOUND OR rec.expires_at<=clock_timestamp() OR NOT erp_team.safe_role(rec.role_id)
        OR credential IS NULL OR credential NOT LIKE '$argon2id$%'
        OR EXISTS (SELECT FROM public.user_roles WHERE user_id=rec.user_id)
        OR EXISTS (SELECT FROM public.user_company_roles WHERE user_id=rec.user_id AND is_active)
    THEN RETURN false; END IF;
    PERFORM set_config('erp.actor_id',rec.user_id::text,true);
    INSERT INTO public.user_companies (user_id,company_id) VALUES (rec.user_id,rec.company_id)
        ON CONFLICT DO NOTHING;
    INSERT INTO public.user_company_roles (user_id,company_id,role_id,is_active,assigned_at)
        VALUES (rec.user_id,rec.company_id,rec.role_id,true,clock_timestamp() AT TIME ZONE 'UTC')
        ON CONFLICT (user_id,company_id,role_id)
        DO UPDATE SET is_active=true,assigned_at=excluded.assigned_at;
    UPDATE public.users SET is_active=true,password_hash=credential WHERE id=rec.user_id;
    UPDATE erp_team.members SET status='active',version=version+1,code_digest=NULL,expires_at=NULL
        WHERE user_id=rec.user_id;
    INSERT INTO erp_team.events (company_id,actor_id,user_id,action,role_id)
        VALUES (rec.company_id,rec.user_id,rec.user_id,'activate',rec.role_id);
    RETURN true;
END $$;

REVOKE ALL ON ALL FUNCTIONS IN SCHEMA erp_team FROM PUBLIC;
GRANT EXECUTE ON FUNCTION erp_team.change, erp_team.activate, erp_team.session_version,
    erp_team.admin_access TO erp_user;
RESET ROLE;

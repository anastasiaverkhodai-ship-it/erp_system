-- Used only for hosted installations. No administrator privileges go to the API.
SET LOCAL ROLE erp_team_worker;
SET LOCAL search_path = pg_catalog, pg_temp;
CREATE TABLE erp_team.authenticators (
    user_id integer PRIMARY KEY REFERENCES public.users,
    material bytea NOT NULL CHECK(octet_length(material)=48),
    last_counter bigint NOT NULL CHECK(last_counter>=0),
    linked_hash text NOT NULL
);
REVOKE ALL ON erp_team.authenticators FROM PUBLIC;
CREATE FUNCTION erp_team.enrol(mail text, sealed bytea, counter bigint)
RETURNS boolean LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $$
DECLARE
    uid integer;
    pwd text;
BEGIN
    SELECT id,password_hash INTO uid,pwd FROM public.users WHERE email=mail AND is_active;
    IF NOT FOUND THEN RETURN false; END IF;
    IF session_user='erp_installer' AND erp_team.session_version(uid,pwd)=0 THEN
        INSERT INTO erp_team.authenticators VALUES (uid,sealed,counter,pwd);
    ELSIF session_user='erp_user' AND current_setting('erp.actor_id',true)=uid::text
          AND erp_team.session_version(uid,pwd)>0 THEN
        INSERT INTO erp_team.authenticators AS a VALUES (uid,sealed,counter,pwd)
        ON CONFLICT (user_id) DO UPDATE SET material=sealed,last_counter=counter,linked_hash=pwd
        WHERE a.linked_hash<>pwd;
    ELSE RETURN false;
    END IF;
    RETURN FOUND;
END $$;
CREATE FUNCTION erp_team.factor(uid integer, checked text)
RETURNS bytea LANGUAGE sql SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $$
    SELECT material FROM erp_team.authenticators
    WHERE user_id=uid AND linked_hash=checked AND erp_team.session_version(uid,checked) IS NOT NULL
$$;
CREATE FUNCTION erp_team.consume(uid integer, checked text, counter bigint)
RETURNS boolean LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $$
BEGIN
    IF abs(floor(extract(epoch FROM clock_timestamp())/30)-counter)>1 THEN RETURN false; END IF;
    UPDATE erp_team.authenticators SET last_counter=counter
    WHERE user_id=uid AND linked_hash=checked AND last_counter<counter
        AND erp_team.session_version(uid,checked) IS NOT NULL;
    RETURN FOUND;
END $$;
REVOKE ALL ON FUNCTION erp_team.enrol,erp_team.factor,erp_team.consume FROM PUBLIC;
GRANT EXECUTE ON FUNCTION erp_team.enrol,erp_team.factor,erp_team.consume TO erp_user;
GRANT EXECUTE ON FUNCTION erp_team.enrol TO erp_installer;
RESET ROLE;

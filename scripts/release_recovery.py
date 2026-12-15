"""Restore a just-created synthetic backup into a second, independent private cluster."""
from __future__ import annotations

from contextlib import contextmanager
import hashlib
import os
from pathlib import Path
import re
import secrets
import stat

from sqlalchemy.engine import URL

from scripts import run_phase24_acceptance as base


def database_url(directory, name, username):
    return URL.create("postgresql+asyncpg", username=username, database=name,
                      query={"host": str(directory), "port": base.PORT}).render_as_string(hide_password=False)


def check_private(run):
    """Refuse an inherited, remote or different server before creating any dump."""
    folder = Path(run.env["PGHOST"])
    db = run.env["PGDATABASE"]
    base.require(re.fullmatch(r"erp_r3_copy_[0-9a-f]{16}", db), "Unexpected test database")
    base.require(folder.is_absolute() and folder.resolve() == folder
                 and re.fullmatch("p13cluster_[a-z0-9_]{8}", folder.name)
                 and folder.stat().st_uid == os.geteuid()
                 and stat.S_IMODE(folder.stat().st_mode) == 0o700, "Private cluster directory required")
    base.require(run.env["PGUSER"] == base.OWNER and run.env["PGPORT"] == base.PORT
                 and run.env.get("RUN_POSTGRES_E2E") == "1", "Unexpected test role or port")
    sock = folder / f".s.PGSQL.{base.PORT}"
    base.require(stat.S_ISSOCK(sock.lstat().st_mode) and not sock.stat().st_mode & 0o077,
                 "Private database socket required")
    identity = run.sql("database_identity", """
        SELECT current_database(), current_user, current_setting('data_directory'),
               current_setting('listen_addresses'), pg_get_userbyid(datdba)
        FROM pg_database WHERE datname=current_database()""")
    owner = identity.split("|")[-1]
    base.require(owner in (base.RUNTIME, base.OWNER)
                 and identity == f"{db}|{base.OWNER}|{folder}/pg||{owner}", "Wrong source cluster")
    return owner


def catalog(run):
    # PostgreSQL may restore owner-only default grants as NULL. Compare the
    # actual owner, grantor, grantee, privilege and grant option including defaults.
    rows = run.sql("structure", """
        SELECT jsonb_build_array('relation', c.relkind, c.relname, pg_get_userbyid(c.relowner),
            pg_get_userbyid(a.grantor), CASE WHEN a.grantee=0 THEN 'PUBLIC' ELSE pg_get_userbyid(a.grantee) END,
            a.privilege_type, a.is_grantable)::text
          FROM pg_class c LEFT JOIN LATERAL aclexplode(coalesce(c.relacl,acldefault(
            CASE WHEN c.relkind='S' THEN 's'::"char" ELSE 'r'::"char" END, c.relowner))) a ON true
          WHERE c.relnamespace='public'::regnamespace AND c.relkind IN ('r','S','v')
        UNION ALL SELECT jsonb_build_array('trigger',t.tgname,t.tgenabled,pg_get_triggerdef(t.oid))::text
          FROM pg_trigger t WHERE NOT t.tgisinternal
        UNION ALL SELECT jsonb_build_array('routine',p.proname,pg_get_functiondef(p.oid),
            pg_get_userbyid(p.proowner),p.proacl::text)::text FROM pg_proc p
          WHERE p.pronamespace='public'::regnamespace AND p.prokind IN ('f','p')
        ORDER BY 1;""")
    # Only the simple varchar-literal ARRAY cast of the trigger is rewritten
    # by pg_restore. Match whole literal lists; retain order, spelling and types.
    rows = "\n".join(normalize_trigger(row) if row.startswith('["trigger",') else row
                     for row in rows.splitlines())
    return {"rows": len(rows.splitlines()), "sha256": base.digest(rows.encode())}


def normalize_trigger(row):
    literal = r"'[a-z_]+'::character varying"
    return re.sub(r"\(ARRAY\[(" + literal + r"(?:, " + literal + r")*)\]\)::text\[\]",
                  lambda m: "ARRAY[" + ", ".join(f"({v})::text" for v in m[1].split(", ")) + "]", row)


def fingerprint(run):
    # Read all application tables, not only the 16 covered by the release scenarios.
    sql = r"""
        SELECT format(
         $query$SELECT %L, count(*),
             encode(sha256(convert_to(coalesce(string_agg(h, '' ORDER BY h), ''), 'UTF8')), 'hex')
           FROM (SELECT encode(sha256(convert_to(to_jsonb(r)::text, 'UTF8')), 'hex') h
                 FROM public.%I r) AS rows$query$, tablename, tablename)
         FROM pg_tables WHERE schemaname = 'public' ORDER BY tablename
        \gexec
        SELECT format('SELECT %L, last_value, is_called FROM public.%I', sequencename, sequencename)
        FROM pg_sequences WHERE schemaname = 'public' ORDER BY sequencename
        \gexec
    """
    raw = run.sql("all_relations", sql)
    tables, sequences = {}, {}
    for entry in raw.splitlines():
        key, value, signature = entry.split("|")
        if signature in ("t", "f"):
            sequences[key] = (int(value), signature)
        else:
            base.require(re.fullmatch("[a-f0-9]{64}", signature), "Invalid row digest")
            tables[key] = (int(value), signature)
    base.require("alembic_version" in tables and tables["companies"][0] > 0 and sequences,
                 "Missing application data")
    structure = run.sql("object_definitions", """
        BEGIN;
        -- Parse the emitted CHECK expressions on both sides with PostgreSQL.
        -- pg_dump can re-associate nested AND and distribute varchar[] casts.
        -- No constraints on the application tables are modified.
        DO $reparse$
        DECLARE item record;
        BEGIN
            FOR item IN SELECT DISTINCT conrelid FROM pg_constraint
                    WHERE connamespace='public'::regnamespace AND contype='c' AND conrelid<>0 LOOP
                EXECUTE format('CREATE TEMP TABLE %I (LIKE %s) ON COMMIT DROP',
                     'release_check_' || item.conrelid, item.conrelid::regclass);
            END LOOP;
            FOR item IN SELECT conrelid, conname, pg_get_constraintdef(oid) AS definition
                    FROM pg_constraint WHERE connamespace='public'::regnamespace AND contype='c'
                    AND conrelid<>0 LOOP
                EXECUTE format('ALTER TABLE pg_temp.%I ADD CONSTRAINT %I %s',
                    'release_check_' || item.conrelid, item.conname, item.definition);
            END LOOP;
        END
        $reparse$;
        SELECT 'constraint',rel.relname,con.conname,concat_ws(':',con.convalidated,
            pg_get_constraintdef(CASE WHEN con.contype='c' THEN parsed.oid ELSE con.oid END))
          FROM pg_constraint con JOIN pg_class rel ON con.conrelid=rel.oid
          LEFT JOIN pg_class tmp ON tmp.relnamespace=pg_my_temp_schema()
            AND tmp.relname='release_check_' || rel.oid
          LEFT JOIN pg_constraint parsed ON parsed.conrelid=tmp.oid AND parsed.conname=con.conname
          WHERE rel.relnamespace='public'::regnamespace
        UNION ALL SELECT 'index',tablename,indexname,indexdef FROM pg_indexes WHERE schemaname='public'
        UNION ALL SELECT 'view',viewname,viewowner,definition FROM pg_views WHERE schemaname='public'
        UNION ALL SELECT 'column',table_name,column_name,concat_ws(':',data_type,is_nullable,column_default)
          FROM information_schema.columns WHERE table_schema='public'
        ORDER BY 1,2,3,4; ROLLBACK;""")
    return dict(tables=len(tables), sequences=len(sequences), rows=sum(n for n, _ in tables.values()),
                rows_and_counters_sha256=base.digest(raw.encode()), ddl_sha256=base.digest(structure.encode()),
                catalog=catalog(run), permissions=base.digest(run.sql(
                    "acl", """SELECT c.relname, a.attname, a.attacl::text FROM pg_attribute a
                    JOIN pg_class c ON c.oid=a.attrelid WHERE c.relnamespace='public'::regnamespace
                    AND a.attacl IS NOT NULL ORDER BY 1,2""").encode()))


@contextmanager
def restored_database(source, label, owner):
    """No externally supplied archive, connection URL, shell or target name."""
    out = source.out / label
    out.mkdir(mode=0o700)
    report = source.report[label] = {"steps": []}
    backup = base.Run(source.root, out, source.env.copy(), report)
    base.require(check_private(backup) == owner, "Wrong database owner")
    before = fingerprint(backup)
    with base.cluster_directory() as folder:
        pg = folder / "pg"
        archive = folder / "snapshot.dump"
        name = "erp_r3_copy_" + secrets.token_hex(8)
        base.require(name != source.env["PGDATABASE"] and str(folder) != source.env["PGHOST"],
                     "Restore target must be separate")
        backup.execute("dump", ["pg_dump", "--format=custom", "--no-tablespaces",
                                "--file", str(archive), "--dbname", backup.env["PGDATABASE"]])
        report.update(bytes=archive.stat().st_size, source=before)
        with archive.open("rb") as stream:
            report["archive_sha256"] = hashlib.file_digest(stream, "sha256").hexdigest()
        backup.execute("toc", ["pg_restore", "--list", str(archive)])
        env = base.environment(source.root, folder)
        env.update(PGHOST=str(folder), PGPORT=base.PORT, PGUSER=base.OWNER, PGDATABASE=name,
                   PGPASSFILE=str(folder / "empty-passfile"), PGCONNECT_TIMEOUT="4", RUN_POSTGRES_E2E="1",
                   DATABASE_URL=database_url(folder, name, base.OWNER))
        target = base.Run(source.root, out, env, report)
        target.execute("init", ["initdb", "-D", str(pg), "--auth-host=reject", "--auth-local=trust",
                                 "--username=" + base.OWNER, "--encoding=UTF8", "--locale=C", "--no-instructions"])
        ctl = ["pg_ctl", "-D", str(pg), "-w"]
        try:
            target.execute("start", [*ctl, "start", "-l", str(out / "postgres.log"), "-o",
                           f"-p {base.PORT} -k {folder} -c listen_addresses='' -c unix_socket_permissions=0700 "
                           "-c max_locks_per_transaction=192"])
            ident = target.sql("target", "SELECT current_setting('data_directory'), "
                               "current_setting('listen_addresses'), current_user", database="postgres")
            base.require(ident == f"{pg}||{base.OWNER}", "Not the private restore target")
            target.sql("roles", f"""CREATE ROLE erp_user LOGIN NOINHERIT NOSUPERUSER NOCREATEDB
                    NOCREATEROLE NOBYPASSRLS;
                CREATE ROLE erp_snapshot_owner NOLOGIN;
                CREATE ROLE erp_receipt_reader NOLOGIN;
                CREATE DATABASE "{name}" OWNER {owner} TEMPLATE template0;""", database="postgres")
            # Refuse a changed archive before sending any of it to the new server.
            with archive.open("rb") as stream:
                base.require(hashlib.file_digest(stream, "sha256").hexdigest() == report["archive_sha256"],
                             "Archive integrity check failed")
            target.execute("restore", ["pg_restore", "--exit-on-error", "--single-transaction",
                                       "--dbname", name, str(archive)])
            target.out = out / "restored"
            target.out.mkdir(mode=0o700)
            base.require(check_private(target) == owner, "Unexpected restore owner")
            after = fingerprint(target)
            report["restored"] = after
            base.require(before == after, "Restore mismatch: " + ", ".join(k for k in before if before[k] != after[k]))
            target.migration("schema", "check")
            base.require(target.sql("head", "SELECT version_num FROM alembic_version") == base.PG_HEAD,
                         "Unexpected restored migration head")
            yield target
        finally:
            if (pg / "postmaster.pid").exists():
                target.execute("shutdown", [*ctl, "stop", "-m", "fast"])
    report["backup_and_target_removed"] = not folder.exists()
    base.require(report["backup_and_target_removed"], "Private restore cleanup failed")

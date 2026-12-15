"""Repeatable release checks. Only a new socket-only cluster and a clean Git export."""
from __future__ import annotations

import argparse
from contextlib import contextmanager
import hashlib
from importlib.metadata import version
import json
import os
from pathlib import Path
import re
import secrets
import shutil
import stat
import subprocess
import sys
import tarfile
import tempfile
import time
import xml.etree.ElementTree as ET

ROOT = Path(__file__).resolve().parents[1]
PG_HEAD, PREVIOUS = "p21ex261214", "p20ctl261214"
# These are local fixture identities required by require_private_socket().
OWNER = "anastasia"
RUNTIME = "erp_user"
PORT = "55437"
CHECKS = ("profit_tax", "management", "budget", "treasury", "fx", "reports", "control", "exchange")
BUSINESS = ("trade", "vat", "finance", "history")
NEW_PG = tuple(f"tests/test_phase24_{name}_postgresql.py" for name in BUSINESS)
NEW_OFFLINE = ("tests/test_phase24_runner.py", "tests/test_phase24_sources.py")
SUPPORT = ("tests/test_control_postgresql.py", "tests/test_exchange_postgresql.py")
ADAPTERS = {
    "tests/test_posted_journal_header_security_postgresql.py": "tests/phase24_journal.py",
    "tests/test_cash_direct_sql_postgresql.py": "tests/phase24_cash.py",
    "tests/test_cash_physical_concurrency_postgresql.py": "tests/phase24_cash.py",
}
HISTORY = (
    "journal_entries", "journal_entry_lines", "trade_documents", "stock_lots",
    "counterparty_open_items", "payments", "payment_settlement_allocations",
    "vat_declarations", "vat_declaration_export_artifacts", "payroll_calculations",
    "payroll_disbursements", "fx_events", "control_events", "control_audit",
    "exchange_files", "exchange_events",
)
IMMUTABLE = {
    "fx_events": ("sequence_no", "Immutable FX history"),
    "control_events": ("reason", "Immutable approval history"),
    "control_audit": ("entity", "Immutable control audit history"),
    "exchange_files": ("size", "Immutable exchange history"),
    "exchange_events": ("attempts", "Immutable exchange history"),
}


def require(ok, message):
    if not ok:
        raise RuntimeError(message)


def digest(data):
    return hashlib.sha256(data).hexdigest()


def environment(root, private):
    # No inherited libpq variables, .env, service profiles, pytest arguments or app secrets.
    return dict(PATH=os.environ["PATH"], HOME=str(private), LC_ALL="C", USER=OWNER,
                PYTHONPATH=os.pathsep.join(map(str, (root, root / "tests/hr", root / "tests"))),
                PYTHONDONTWRITEBYTECODE="1", PYTHONNOUSERSITE="1", JWT_SECRET=secrets.token_urlsafe(48),
                DATABASE_URL="postgresql+asyncpg://offline@127.0.0.1:1/offline")


def export_tree(dest, tree):
    require(tree == "HEAD" or re.fullmatch("[0-9a-f]{40}", tree), "Expected HEAD or a full object ID")
    git = ["git", "--no-optional-locks", "-C", str(ROOT)]
    oid = subprocess.check_output(git + ["rev-parse", "--verify", tree + "^{tree}"], text=True).strip()
    require(re.fullmatch("[0-9a-f]{40}", oid), "No source tree")
    archive = dest.parent / "source.tar"
    subprocess.run(git + ["archive", "--format=tar", "-o", str(archive), oid], check=True)
    with tarfile.open(archive) as source:
        for member in source.getmembers():
            path = Path(member.name)
            require((member.isfile() or member.isdir()) and not path.is_absolute()
                    and ".." not in path.parts and ".env" not in path.parts,
                    "Unexpected links, special files, paths or environment in release tree")
        source.extractall(dest, filter="data")
    return oid


def module(path):
    return path.removesuffix(".py").replace("/", ".")


def canonical(case):
    name, case_id = case
    if name == "tests.phase24_journal":
        name = "tests.test_posted_journal_header_security_postgresql"
    if name == "tests.phase24_cash":
        name = ("tests.test_cash_physical_concurrency_postgresql" if case_id.startswith("test_same_desk_")
                else "tests.test_cash_direct_sql_postgresql")
    return name, case_id


def selection(previous, mode):
    extra = NEW_OFFLINE if mode == "offline" else NEW_PG
    source = previous["test_files"]
    require(len(source) == len(set(source)), "Duplicate baseline modules")
    if mode == "scenarios":
        source = [p for p in source if p.startswith("tests/test_phase23_") or p in SUPPORT]
    files = list(dict.fromkeys(ADAPTERS.get(p, p) for p in source)) + list(extra)
    require(all(re.fullmatch(r"tests/(?:\w+/)*\w+\.py", p) for p in files), "Invalid test module")
    return files


def verify_cases(path, previous, mode):
    root = ET.parse(path)
    suites = list(root.iter("testsuite"))
    require(not any(root.find(f".//{tag}") is not None for tag in ("failure", "error", "skipped")),
            "Unexpected JUnit result")
    require(suites and all(s.get(k) == "0" for s in suites for k in ("skipped", "errors", "failures")),
            "Failures, errors, or skipped tests")
    cases = [canonical((c.get("classname", ""), c.get("name", ""))) for c in root.iter("testcase")]
    require(all(t and n for t, n in cases), "Incomplete test identity")
    require(cases and len(cases) == len(set(cases)), "Empty or duplicate test IDs")
    fresh = {module(p) for p in (NEW_OFFLINE if mode == "offline" else NEW_PG)}
    counts = {m: sum(t == m for t, _ in cases) for m in sorted(fresh)}
    require(all(counts.values()), "Missing Phase 24 module")
    if mode == "offline":
        require(counts == {"tests.test_phase24_runner": 7, "tests.test_phase24_sources": 26},
                "Incomplete Phase 24 runner or source checks")
    else:
        require(all(count == 2 for count in counts.values()), "Expected two scenarios per Phase 24 domain")
    base = sorted((t, n) for t, n in cases if t not in fresh)
    if mode != "scenarios":
        require(len(base) == previous["passed"] and digest(json.dumps(base).encode()) == previous["ids_sha256"],
                "Regression selection drifted from the accepted Phase 23 set")
    else:
        expected = {module(p) for p in selection(previous, mode)}
        require({t for t, _ in cases} == expected and len(cases) == 61, "Missing scenario family or case")
    return dict(passed=len(cases), failures=0, errors=0, skipped=0, phase24=counts,
                baseline_count=len(base), ids_sha256=digest(json.dumps(sorted(cases)).encode()),
                junit_sha256=digest(path.read_bytes()), baseline_replayed=mode != "scenarios",
                extra_subtests=sum(int(s.get("tests")) for s in suites) - len(cases))


class Run:
    def __init__(self, root, out, env, report):
        self.root, self.out, self.env, self.report = root, out, env, report

    def execute(self, label, command, *, sql=None, rejection=None):
        print(f"  {label}", flush=True)
        started = time.monotonic()
        result = subprocess.run(command, cwd=self.root, env=self.env, input=sql,
                                capture_output=True, text=True, timeout=2400)
        log = result.stdout + result.stderr
        (self.out / (label + ".log")).write_text(log, encoding="utf-8")
        self.report["steps"].append(dict(name=label, exit=result.returncode, rejection=rejection,
                                         seconds=round(time.monotonic() - started, 2),
                                         sha256=digest(log.encode())))
        if rejection:
            require(result.returncode != 0 and rejection in log, f"{label} did not reject as expected")
        else:
            require(result.returncode == 0, f"{label} failed, see {label}.log")
        return result.stdout.strip()

    def sql(self, label, query, *, database=None, rejection=None):
        return self.execute(label, ["psql", "-X", "-qAt", "-v", "ON_ERROR_STOP=1",
                                    "-d", database or self.env["PGDATABASE"]], sql=query, rejection=rejection)

    def migration(self, label, *args, rejection=None):
        return self.execute(label, [sys.executable, "-B", "-m", "alembic", *args], rejection=rejection)

    def tests(self, mode):
        kind = "offline" if mode == "offline" else "postgresql"
        prior = json.loads((self.root / "docs/phase23_checks.json").read_text())["runs"][kind]
        files = selection(prior, mode)
        xml = self.out / (kind + ".xml")
        args = [sys.executable, "-B", "-m", "pytest", "-q", "--tb=short", "-x", "-p", "no:cacheprovider",
                *files, "--junitxml=" + str(xml)]
        log = self.execute(kind, args)
        result = verify_cases(xml, prior, mode)
        warnings = re.search(r"(\d+) warnings?\b", log.splitlines()[-1])
        result.update(files=files, warnings=int(warnings[1]) if warnings else 0)
        self.report["runs"][kind] = result
        print(f"  {kind} passed {result['passed']}", flush=True)

    def catalog(self, name):
        rows = self.sql(name, """SELECT jsonb_build_array('table',c.relname,pg_get_userbyid(c.relowner),c.relacl::text)::text FROM pg_class c JOIN pg_namespace n ON n.oid=c.relnamespace WHERE n.nspname='public' AND c.relkind IN ('r','S')
 UNION ALL SELECT jsonb_build_array('trigger',t.tgname,t.tgenabled,pg_get_triggerdef(t.oid))::text FROM pg_trigger t WHERE NOT t.tgisinternal
 UNION ALL SELECT jsonb_build_array('routine',p.proname,pg_get_functiondef(p.oid),pg_get_userbyid(p.proowner),p.proacl::text)::text FROM pg_proc p JOIN pg_namespace n ON n.oid=p.pronamespace WHERE n.nspname='public' AND p.proname LIKE 'erp_%'
 ORDER BY 1;""")
        return {"rows": len(rows.splitlines()), "sha256": digest(rows.encode())}

    def access(self, suffix):
        rows = self.sql("grants_" + suffix, """SELECT c.relname,priv,case when c.relkind='S' then has_sequence_privilege('erp_user',c.oid,priv)
     else has_table_privilege('erp_user',c.oid,priv) end FROM pg_class c
     cross join lateral unnest(case when c.relkind='S' then array['SELECT','USAGE','UPDATE'] else array['SELECT','INSERT','UPDATE','DELETE','TRUNCATE','REFERENCES','TRIGGER'] end) priv
     WHERE c.relnamespace='public'::regnamespace and c.relkind in ('r','S')
     UNION ALL SELECT c.relname,a.attname::text||'.UPDATE',has_column_privilege('erp_user',c.oid,a.attnum,'UPDATE')
     from pg_class c join pg_attribute a on a.attrelid=c.oid and a.attnum>0 and not a.attisdropped
     where c.relkind='r' and c.relnamespace='public'::regnamespace order by 1,2""")
        checks = {}
        for module_name in CHECKS:
            query = (self.root / f"scripts/check_{module_name}_access.sql").read_text()
            checks[module_name] = self.sql(f"{module_name}_{suffix}", "SET ROLE erp_user;\n" + query)
        # The migration alone does not grant all deployment privileges.
        require("erp_user|companies|SELECT" in checks["profit_tax"].splitlines(), "Unexpected default access")
        return {"rows": len(rows.splitlines()), "sha256": digest(rows.encode()),
                "preflight": {k: digest(v.encode()) for k, v in checks.items()}}

    def fingerprint(self, stage):
        # Canonical row bytes, independent of physical heap order. No row contents in the report.
        query = " UNION ALL ".join(
            f"""SELECT '{table}', count(*),
                   encode(sha256(convert_to(coalesce(string_agg(h, '' ORDER BY h), ''), 'UTF8')), 'hex')
                FROM (SELECT encode(sha256(convert_to(to_jsonb(r)::text, 'UTF8')), 'hex') h
                      FROM public.{table} r) AS records""" for table in HISTORY)
        records = [row.split("|") for row in self.sql(stage, query).splitlines()]
        require(len(records) == len(HISTORY) and all(int(n) > 0 for _, n, _ in records),
                f"{stage} is missing business data")
        return {key: dict(rows=int(n), sha256=sha) for key, n, sha in records}

    def verify_guards(self):
        for table, (column, error) in IMMUTABLE.items():
            commands = {
                "update": f"UPDATE {table} SET {column}={column}",
                "delete": f"DELETE FROM {table}",
                "truncate": "TRUNCATE " + (table + ",exchange_events" if table == "exchange_files" else table),
            }
            for verb, command in commands.items():
                self.sql(f"blocked_{verb}_{table}", f"BEGIN; {command}; ROLLBACK;", rejection=error)
        self.sql("blocked_fk", "BEGIN; TRUNCATE exchange_files; ROLLBACK;",
                 rejection="cannot truncate a table referenced in a foreign key constraint")
        self.migration("blocked_downgrade", "downgrade", PREVIOUS, rejection="Cannot remove exchange history")

    def initialize(self):
        self.migration("base", "upgrade", PREVIOUS)
        self.sql("seed", """INSERT INTO companies (name,is_active,created_at,inventory_valuation_method)
                VALUES ('Phase24 legacy check',true,'2025-01-01','fifo')""")
        legacy = "SELECT row_to_json(c)::text FROM companies c WHERE name='Phase24 legacy check'"
        before = self.sql("legacy_before", legacy)
        require("Phase24 legacy check" in before, "Missing test company")
        head = "SELECT version_num FROM alembic_version"
        self.migration("upgrade", "upgrade", "head")
        require(self.sql("head", head) == PG_HEAD, "Review baseline for new migrations")
        self.migration("schema", "check")
        initial = self.catalog("catalog_before")
        self.migration("down", "downgrade", PREVIOUS)
        require(self.sql("down_head", head) == PREVIOUS and self.sql(
            "down_structure", "SELECT to_regclass('exchange_files') IS NULL AND "
            "to_regclass('exchange_events') IS NULL AND to_regclass('control_events') IS NOT NULL") == "t",
            "Wrong downgrade state")
        self.migration("restore", "upgrade", "head")
        self.migration("restored_schema", "check")
        require(self.catalog("catalog_after") == initial and self.sql("legacy_after", legacy) == before,
                "Migration round trip altered schema or data")
        self.report.update(head=PG_HEAD, downgrade=PREVIOUS, catalog=initial)
        return legacy, before

    def postgres(self, mode, private):
        from sqlalchemy.engine import URL
        require(private.stat().st_uid == os.geteuid() and stat.S_IMODE(private.stat().st_mode) == 0o700,
                "Private directory required")
        db = "erp_r3_copy_" + secrets.token_hex(8)
        pg = private / "pg"
        conn = URL.create("postgresql+asyncpg", username=OWNER, database=db,
                          query={"host": str(private), "port": PORT})
        owner_url = conn.render_as_string(hide_password=False)
        self.env.update(PGHOST=str(private), PGPORT=PORT, PGUSER=OWNER, PGDATABASE=db,
                        PGPASSFILE=str(private / "no-password-file"), PGCONNECT_TIMEOUT="4",
                        DATABASE_URL=owner_url)
        if mode != "scenarios":
            self.env["NODE_PATH"] = os.environ.get("NODE_PATH", str(ROOT / "node_modules"))
            if os.environ.get("ERP_TEST_CHROMIUM"):
                self.env["ERP_TEST_CHROMIUM"] = os.environ["ERP_TEST_CHROMIUM"]
            for name in ("desk", "exchange", "control", "reports", "fx", "treasury", "budget", "panel"):
                self.env[f"ERP_TEST_{name.upper()}_PREVIEW"] = str(self.out / (name + ".png"))
        self.execute("init", ["initdb", "-D", str(pg), "--auth-host=reject", "--auth-local=trust",
                              "--username=" + OWNER, "--encoding=UTF8", "--locale=C", "--no-instructions"])
        ctl = ["pg_ctl", "-D", str(pg), "-w"]
        start = ["-l", str(self.out / "postgres.log"), "-o",
                 f"-p {PORT} -k {private} -c listen_addresses='' -c unix_socket_permissions=0700 "
                 "-c max_locks_per_transaction=192"]
        identity = ("SELECT current_setting('data_directory')||'|'||current_setting('listen_addresses')"
                    "||'|'||current_user")
        try:
            self.execute("start", [*ctl, "start", *start])
            require(self.sql("identity", identity, database="postgres") == f"{pg}||{OWNER}",
                    "Unexpected database host or identity")
            self.sql("roles", f"""CREATE ROLE erp_user LOGIN NOINHERIT NOSUPERUSER NOCREATEDB
                    NOCREATEROLE NOBYPASSRLS;
                CREATE ROLE erp_snapshot_owner NOLOGIN;
                CREATE ROLE erp_receipt_reader NOLOGIN;
                CREATE DATABASE "{db}" OWNER erp_user TEMPLATE template0;""", database="postgres")
            self.report["postgresql"] = self.sql("version", "SHOW server_version")
            legacy, before = self.initialize()
            access = self.access("before")
            self.env.update(ERP_TEST_ADMIN_USER=OWNER, ERP_TEST_ADMIN_SOCKET=str(private),
                            ERP_TEST_OBSERVER_DATABASE_URL=owner_url, RUN_POSTGRES_E2E="1",
                            DATABASE_URL=conn.set(username=RUNTIME).render_as_string(hide_password=False))
            self.tests(mode)
            self.env["DATABASE_URL"] = owner_url
            saved = self.fingerprint("committed")
            self.execute("stop_for_restart", [*ctl, "stop", "-m", "fast"])
            self.execute("restart", [*ctl, "start", *start])
            require(self.sql("reopened", identity) == f"{pg}||{OWNER}", "Reopened wrong cluster")
            require(self.fingerprint("recovered") == saved, "History changed after restart")
            self.verify_guards()
            require(self.fingerprint("protected") == saved, "History changed after blocked writes")
            require(self.sql("legacy_final", legacy) == before, "Legacy company changed")
            require(self.access("after") == access, "Test privileges left behind")
            self.migration("schema_final", "check")
            require(self.sql("final_head", "SELECT version_num FROM alembic_version") == PG_HEAD,
                    "Unexpected schema change")
            self.report.update(history=saved, access=access, restart_verified=True, legacy_preserved=True)
        finally:
            if (pg / "postmaster.pid").exists():
                self.execute("shutdown", [*ctl, "stop", "-m", "fast"])


@contextmanager
def cluster_directory():
    # Keep socket paths short even on macOS and preserve the directory if shutdown fails.
    path = Path(tempfile.mkdtemp(prefix="p13cluster_", dir="/tmp")).resolve()
    try:
        yield path
    finally:
        require(not (path / "pg/postmaster.pid").exists(), f"Cluster still running in {path}")
        shutil.rmtree(path)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--suite", choices=["scenarios", "offline", "postgresql", "release"], default="release")
    parser.add_argument("--tree", default="HEAD", help="Local Git tree or commit SHA, default HEAD")
    args = parser.parse_args()
    require(__debug__ and sys.version_info >= (3, 12), "Use Python 3.12+ without -O")
    out = Path(tempfile.mkdtemp(prefix="erp24-results-", dir="/tmp")).resolve()
    print(f"Results: {out}", flush=True)
    report = dict(status="STOP", suite=args.suite, steps=[], runs={}, python=sys.version.split()[0])
    try:
        with tempfile.TemporaryDirectory(prefix="erp24-source-", dir="/tmp") as work:
            root = Path(work).resolve() / "src"
            report["tree"] = export_tree(root, args.tree)
            report["versions"] = {p: version(p) for p in ("pytest", "pytest-asyncio", "SQLAlchemy", "asyncpg", "alembic")}
            if args.suite in ("release", "offline"):
                Run(root, out, environment(root, root.parent), report).tests("offline")
            if args.suite != "offline":
                with cluster_directory() as private:
                    Run(root, out, environment(root, private), report).postgres(args.suite, private)
                report["cluster_removed"] = not private.exists()
                require(report["cluster_removed"], "Temporary database still exists")
        report["status"] = "PASS"
    finally:
        (out / "result.json").write_text(json.dumps(report, indent=2, ensure_ascii=False) + "\n")
        print(report["status"], out, flush=True)


if __name__ == "__main__":
    main()

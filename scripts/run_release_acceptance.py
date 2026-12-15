"""Verify the release candidate on a disposable export without loading local ERP settings."""
from __future__ import annotations

import argparse
from importlib.metadata import version
import json
from pathlib import Path
import re
import secrets
import sys
import tempfile
import xml.etree.ElementTree as ET

from scripts import run_phase24_acceptance as base
from scripts.release_recovery import check_private, database_url, restored_database

OFFLINE = ("documents", "server", "setup", "recovery", "install", "payroll_64", "first_run", "office_schedule", "team")
POSTGRES = ("server_postgresql", "payroll_64_postgresql", "setup_postgresql")


def check_extra(xml, files, subtests=0):
    suites = list(ET.parse(xml).iter("testsuite"))
    cases = [c for suite in suites for c in suite.findall("testcase")]
    ids = sorted((c.get("classname", ""), c.get("name", "")) for c in cases)
    base.require(cases and all(all(case) for case in ids) and len(ids) == len(set(ids)),
                 "Missing or duplicate release test")
    base.require(all(s.get(k) == "0" for s in suites for k in ("skipped", "errors", "failures"))
                 and sum(int(s.get("tests")) for s in suites) == len(ids) + subtests
                 and not any(c.find(t) is not None for c in cases for t in ("failure", "error", "skipped")),
                 "Incomplete release suite")
    base.require({".".join(module.split(".")[:2]) for module, name in ids} == {base.module(f) for f in files},
                 "Missing release test module")
    return dict(passed=len(ids), extra_subtests=subtests, failures=0, errors=0, skipped=0, files=files,
                junit_sha256=base.digest(xml.read_bytes()), ids_sha256=base.digest(json.dumps(ids).encode()))


def additional(run, kind, modules):
    files = [f"tests/test_release_{name}.py" for name in modules]
    label = "release_" + kind
    xml = run.out / (label + ".xml")
    log = run.execute(label, [sys.executable, "-B", "-m", "pytest", "-q", "--tb=short", "-x",
                              "-p", "no:cacheprovider", *files, "--junitxml=" + str(xml)])
    # unittest subTest entries are counted in testsuite.tests but are not
    # independent testcase IDs. Require one for every pinned distribution.
    subtests = 0
    if "install" in modules:
        subtests = sum(bool(line.strip()) and not line.startswith("#")
                       for line in (run.root / "requirements-release.txt").read_text().splitlines())
        base.require(f"{subtests} subtests passed" in log.splitlines()[-1], "Missing package checks")
    result = check_extra(xml, files, subtests)
    warnings = re.search(r"(\d+) warnings?\b", log.splitlines()[-1])
    result.update(warnings=int(warnings[1]) if warnings else 0)
    run.report["runs"][label] = result
    print(f"  {label} passed {result['passed']}", flush=True)


class Release(base.Run):
    def tests(self, mode):
        if mode == "offline":
            additional(self, mode, OFFLINE)
            super().tests(mode)
            return
        from scripts.release_pilot import rehearse

        base.require(check_private(self) == base.RUNTIME, "Expected the disposable regression database")
        # Empty database for first installation. Keep the fixture owner used by
        # the Phase 24 harness distinct from the restricted pilot connection.
        name = "erp_r3_copy_" + secrets.token_hex(8)
        self.sql("install_database", f'CREATE DATABASE "{name}" OWNER erp_user TEMPLATE template0',
                 database="postgres")
        folder = Path(self.env["PGHOST"])
        owner = database_url(folder, name, base.OWNER)
        env = dict(self.env, PGDATABASE=name, DATABASE_URL=owner, ERP_TEST_OBSERVER_DATABASE_URL=owner)
        install = base.Run(self.root, self.out, env, self.report)
        install.migration("install_schema", "upgrade", "head")
        install.env["DATABASE_URL"] = database_url(folder, name, base.RUNTIME)
        additional(install, "postgresql", POSTGRES)
        rehearse(self)
        super().tests(mode)
        saved = self.fingerprint("saved")
        rights = self.access("saved")
        with restored_database(self, "recovery", base.RUNTIME) as target:
            target.verify_guards()
            base.require(target.fingerprint("guarded") == saved and target.access("recovered") == rights,
                         "Restored history or access changed")
            self.report["recovery"].update(guards_verified=True, access_verified=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--suite", choices=["scenarios", "offline", "postgresql", "release"], default="release")
    parser.add_argument("--tree", default="HEAD")
    args = parser.parse_args()
    base.require(__debug__ and sys.version_info >= (3, 12), "Use Python 3.12+ without -O")
    out = Path(tempfile.mkdtemp(prefix="erp-release-results-", dir="/tmp")).resolve()
    print(f"Results: {out}", flush=True)
    report = dict(status="STOP", suite=args.suite, steps=[], runs={}, python=sys.version.split()[0])
    try:
        with tempfile.TemporaryDirectory(prefix="erp-release-code-", dir="/tmp") as work:
            root = Path(work).resolve() / "src"
            report["tree"] = base.export_tree(root, args.tree)
            # Do not silently run an edited local driver against another release.
            for script in ("run_phase24_acceptance", "run_release_acceptance", "release_recovery", "release_pilot"):
                path = Path("scripts") / (script + ".py")
                base.require((base.ROOT / path).read_bytes() == (root / path).read_bytes(),
                             "Use the driver from the release under test")
            report["versions"] = {p: version(p) for p in ("pytest", "pytest-asyncio", "SQLAlchemy", "asyncpg", "alembic")}
            if args.suite in ("release", "offline"):
                Release(root, out, base.environment(root, root.parent), report).tests("offline")
            if args.suite != "offline":
                with base.cluster_directory() as private:
                    Release(root, out, base.environment(root, private), report).postgres(args.suite, private)
                report["cluster_removed"] = not private.exists()
                base.require(report["cluster_removed"], "Temporary database still exists")
        report["status"] = "PASS"
    finally:
        (out / "result.json").write_text(json.dumps(report, indent=2, ensure_ascii=False) + "\n")
        print(report["status"], out, flush=True)


if __name__ == "__main__":
    main()

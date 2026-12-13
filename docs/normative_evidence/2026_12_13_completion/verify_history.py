"""Cross-check the incremental annex test record and its base using only Git."""
import csv
from datetime import datetime
from hashlib import sha256
from io import StringIO
import json
import subprocess
import sys

from verify_closure import FOLDER, ROOT, SCOPE, require, verify


def verify_history(commit="HEAD"):
    def git(*args):
        return subprocess.check_output(["git", "--no-optional-locks", *args], cwd=ROOT)

    def digest(ids):
        return sha256("\n".join(sorted(ids)).encode()).hexdigest()

    current = git("rev-parse", "--verify", "--end-of-options", commit + "^{commit}").decode().strip()
    base = git("rev-parse", current + "^").decode().strip()
    report = json.loads(git("show", current + ":" + FOLDER + "/history_checks.json"))
    require(base == report["base"], "Wrong base revision")
    verify(base)
    changed = set(git("diff", "--name-only", base, current, "--", *SCOPE).decode().splitlines())
    require(changed == set(report["source_changes"]), "Unexpected source changes")
    for path, fingerprint in report["source_changes"].items():
        require(sha256(git("show", current + ":" + path)).hexdigest() == fingerprint, path)
    raw = git("show", current + ":" + FOLDER + "/closure_cases.csv")
    require(raw == git("show", base + ":" + FOLDER + "/closure_cases.csv")
            and sha256(raw).hexdigest() == report["base_registry_sha256"], "Changed base registry")
    previous = {r["junit_id_sha256"]: r for r in csv.DictReader(StringIO(raw.decode()))}
    latest = set()
    prior_run = set()
    freeze = datetime.fromisoformat(report["last_implementation_change_utc"])
    for name, run in report["module_runs"].items():
        require(all(m.startswith("tests.hr.test_") for m in run["modules"]), "Unexpected module")
        sources = {"/".join(m.split(".")[:3]) + ".py" for m in run["modules"]}
        ids = {key for key, row in previous.items() if row["source_module"] in sources}
        extra = set(run["new_cases"])
        require(not extra.intersection(previous) and set(run["new_cases"].values()) <= set(run["modules"]),
                "Unexpected new case")
        ids |= extra
        require(run["pass_count"] == len(ids) and digest(ids) == run["ids_sha256"]
                and run["failed"] == run["errors"] == run["skipped"] == 0, name)
        if datetime.fromisoformat(run["started"]) < freeze:
            prior_run |= ids
        else:
            require(not latest.intersection(ids), "Duplicate test in final set")
            latest |= ids

    final = report["after_stabilization"]
    require(digest(latest) == final["ids_sha256"] and len(latest) == final["pass_count"]
            == final["offline"] + final["postgresql"], "Final test set")
    require(len(prior_run & latest) == report["earlier_postgresql_repeats"]
            and len(prior_run - latest) == report["earlier_postgresql_only"], "Prior run overlap")
    require(sorted(latest - previous.keys()) == report["additional_ids"]
            and len(previous.keys() - latest) == report["previous_cases_outside_latest_run"]
            and len(previous.keys() | latest) == report["total_distinct_across_cycles"], "Cumulative counts")
    historic = {key for key, row in previous.items() if row["prior_group"] == "earlier_1393"}
    require(len(historic) == 1393 and len(historic & latest) == report["previous_1393_in_latest_run"],
            "Historical test coverage")
    require(report["status"] == "OPEN" and report["official_generation"] == "BLOCKED"
            and report["not_a_full_erp_regression"] is True, "Incorrect acceptance claim")
    print("Verified", current, len(latest), "tests on the annex update.",
          len(latest - previous.keys()), "new cases. Phase 13 OPEN.")


if __name__ == "__main__":
    verify_history(*sys.argv[1:])

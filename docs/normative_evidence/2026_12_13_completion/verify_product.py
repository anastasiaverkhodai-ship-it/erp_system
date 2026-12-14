"""Verify the development hand-off in Git without opening any database."""
import csv
from datetime import datetime
import gzip
from io import StringIO
import json
import subprocess
import sys

from verify_closure import FOLDER, ROOT, SCOPE, digest, require
from verify_history import verify_history


def verify_product(commit="HEAD"):
    def git(*args):
        return subprocess.check_output(["git", "--no-optional-locks", *args], cwd=ROOT)

    revision = git("rev-parse", "--verify", "--end-of-options", commit + "^{commit}").decode().strip()
    base = git("rev-parse", revision + "^").decode().strip()

    def get(path, expected=None):
        data = git("show", revision + ":" + path)
        require(expected is None or digest(data) == expected, path)
        return data

    def evidence(name, expected=None):
        return get(FOLDER + "/" + name, expected)

    report = json.loads(evidence("product_checks.json"))
    require(base == report["base"], "Wrong product baseline")
    verify_history(base)
    inventory = json.loads(evidence("closure_sources.json"))
    inventory.update(json.loads(evidence("history_checks.json"))["source_changes"])
    changed = report["source_changes"]
    require(set(git("diff", "--name-only", base, revision, "--", *SCOPE).decode().splitlines()) == set(changed),
            "Unexpected files changed")
    for path, checksum in changed.items():
        get(path, checksum)
    inventory.update(changed)
    require(digest(json.dumps(inventory, sort_keys=True).encode()) == report["source_inventory_sha256"],
            "Unexpected tested sources")
    for name in ("closure_sources.json", "history_checks.json", "closure_cases.csv"):
        require(evidence(name) == git("show", base + ":" + FOLDER + "/" + name), "Changed base evidence")

    old = {r["junit_id_sha256"]: r for r in csv.DictReader(StringIO(evidence("closure_cases.csv").decode()))}
    historic = {key for key, row in old.items() if row["prior_group"] == "earlier_1393"}
    raw = evidence("product_cases.csv", report["case_inventory_sha256"])
    rows = list(csv.DictReader(StringIO(raw.decode())))
    cases = {row["junit_id_sha256"]: row for row in rows}
    require(len(rows) == len(cases) == 6363 and old.keys() <= cases.keys(), "Missing or duplicate test IDs")
    require(len(historic) == 1393 and historic == {key for key, r in cases.items()
            if r["prior_group"] == "earlier_1393"}, "Historical coverage")
    runs, counts = report["runs"], report["counts"]
    freeze = datetime.fromisoformat(report["frozen_utc"])
    after = set()
    for key, entry in cases.items():
        require(entry["module"].startswith("tests/hr/") and entry["module"] in inventory
                and entry["result"] == "PASS" and entry["engine"] in ("postgresql", "offline")
                and runs[entry["run"]]["engine"] == entry["engine"], key)
        if key in old:
            require(entry["module"] == old[key]["source_module"] and entry["engine"] == old[key]["engine"], key)
        if datetime.fromisoformat(runs[entry["run"]]["started"]) >= freeze:
            after.add(key)
    for label, run in runs.items():
        keys = sorted(key for key, r in cases.items() if r["run"] == label)
        require(digest("\n".join(keys).encode()) == run["hr_ids_sha256"] and len(keys) == run["pass_count"]
                and run["skipped"] == run["failed"] == run["errors"] == 0
                and run["extra_count"] == {"adjacent": 3303, "portal_0": 1}.get(label, 0), label)
    require(len(cases) == counts["total"] == counts["after_freeze"] + counts["pre_freeze"]
            and len(after) == counts["after_freeze"] and len(after & historic) == counts["prior_ids_after_freeze"]
            and counts["prior_ids_rerun"] == len(historic) and counts["earlier_results_reused"] == 0,
            "Test timing or reuse")
    for engine in ("postgresql", "offline"):
        require(sum(r["engine"] == engine for r in rows) == counts[engine], engine)
    require(counts["failed"] == counts["errors"] == counts["skipped"] == 0
            and counts["adjacent"] == runs["adjacent"]["extra_count"]
            and counts["extra_browser"] == runs["portal_0"]["extra_count"]
            and counts["extra_payslip"] == report["payslip_final_with_controls"]["extra"] == 1
            and report["payslip_final_with_controls"]["hr_repeats"] == 2
            and sum(x["failed"] for x in report["stopped_payslip_runs"]) == 5, "Supplementary checks")
    schema = report["schema"]
    require(schema["before"] == schema["after"] and schema["after"]["rows"] == 973
            and schema["xid_history_unchanged"] and schema["history_downgrade_blocked"], "Schema evidence")
    sources = json.loads(evidence("product_public_sources.json", report["reporting_public_sources_sha256"]))
    for source in sources["retained"]:
        data = get(source["file"], source["stored_sha256"])
        if source["file"].endswith(".gz"):
            data = gzip.decompress(data)
        require(digest(data) == source["original_sha256"], source["file"])
    require(len({item["file"] for item in sources["retained"]}) == 19
            and len(sources["missing_order_416_originals"]) == 4, "Source coverage")
    decision = report["decision"]
    evidence("independent_review/review_manifest.json", decision["review_manifest_sha256"])
    require(decision["development"] == "READY_FOR_BLOCK_14" and decision["phase13"] == "OPEN"
            and decision["official_generation"] == "BLOCKED" and decision["outstanding_field_decisions"] == 205
            and decision["outstanding_r12h"] == 7 and not decision["production_accessed"]
            and not decision["production_migrated"] and not decision["full_erp_regression"], "Release claims")
    print("Verified", revision, len(cases), "HR tests including", len(historic), "historical IDs.",
          "Development hand-off only. Official generation BLOCKED.")


if __name__ == "__main__":
    verify_product(*sys.argv[1:])

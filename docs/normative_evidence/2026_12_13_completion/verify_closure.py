"""Verify the stored Phase 13 test inventory using Git objects only.

Use the commit containing this evidence. No checkout, ERP imports or DB access.
A successful inventory check never authorizes payroll or statutory filing.
"""
from collections import defaultdict
from datetime import datetime
import csv
from hashlib import sha256
from io import StringIO
import json
from pathlib import Path
import subprocess
import sys
import tarfile


ROOT = Path(__file__).resolve().parents[3]
FOLDER = Path(__file__).resolve().parent.relative_to(ROOT).as_posix()
SCOPE = ("app", "alembic", "scripts", "tests", "pytest.ini", "alembic.ini", "requirements.txt")


def require(ok, label):
    if not ok:
        raise ValueError(label)


def digest(value):
    return sha256(value).hexdigest()


def verify(commit="HEAD"):
    def git(*args):
        return subprocess.check_output(["git", "--no-optional-locks", *args], cwd=ROOT)

    revision = git("rev-parse", "--verify", "--end-of-options", commit + "^{commit}").decode().strip()

    def get(name, expected=None):
        value = git("show", revision + ":" + FOLDER + "/" + name)
        require(expected is None or digest(value) == expected, name)
        return value

    report = json.loads(get("closure_checks.json"))
    scope = report["comparison"]
    require(git("rev-parse", revision + "^").decode().strip() == scope["parent"], "Unexpected parent")
    files = json.loads(get("closure_sources.json", report["source_inventory_sha256"]))
    require(len(files) == scope["current_file_count"], "Source count")
    observed = {}
    with subprocess.Popen(["git", "--no-optional-locks", "archive", "--format=tar", revision, *SCOPE],
                          cwd=ROOT, stdout=subprocess.PIPE) as archive:
        with tarfile.open(fileobj=archive.stdout, mode="r|") as tree:
            for member in tree:
                if member.isfile():
                    observed[member.name] = digest(tree.extractfile(member).read())
        require(archive.wait() == 0, "Archive failure")
    require(files == observed, "Tested project files differ")
    get("independent_review/review_manifest.json", report["release"]["review_manifest_sha256"])
    old = get("final_candidate/cases.csv", report["previous_cases_sha256"])
    baseline = {r["junit_id_sha256"]: r for r in csv.DictReader(StringIO(old.decode("utf-8-sig")))}
    content = get("closure_cases.csv", report["case_inventory_sha256"])
    stream = list(csv.DictReader(StringIO(content.decode())))
    cases = {r["junit_id_sha256"]: r for r in stream}
    require(len(cases) == len(stream) == 6273 and len(baseline) == 5934 and baseline.keys() <= cases.keys(),
            "Duplicated or missing tests")
    history = {key for key, value in baseline.items() if value["prior_group"] == "earlier_1393"}
    require(len(history) == 1393, "Historical selection")
    groups = defaultdict(set)
    repeats = 0
    for key, row in cases.items():
        prev = baseline.get(key)
        require(row["status"] == "PASS" and row["source_module"] in files, key)
        require(row["engine"] in ("offline", "postgresql") and
                (row["run"] == "offline") == (row["engine"] == "offline"), "Environment")
        require(row["prior_group"] == (prev["prior_group"] if prev else "added_after_6fb8976"), key)
        require(not prev or prev["source_module"] == row["source_module"], key)
        require(row["stage"] == report["runs"][row["run"]]["stage"], "Run stage")
        groups[row["run"]].add(key)
        if row["replaces_run"]:
            require(row["run"] == "retest01" and row["replaces_run"] != row["run"], "Unexpected repeat")
            repeats += 1
            groups[row["replaces_run"]].add(key)
    extra = report["additional_checks"]
    for row in extra:
        require(row["id_sha256"] not in cases, "Double count")
        groups[row["run"]].add(row["id_sha256"])
    require(set(groups) == set(report["runs"]), "Unmatched run")
    for name, ids in groups.items():
        run = report["runs"][name]
        require(run["passed"] == len(ids) and not any(run[k] for k in ("failed", "errors", "skipped")),
                name + " outcome")
        require(run["ids_sha256"] == digest("\n".join(sorted(ids)).encode()), name + " identifiers")
        after = datetime.fromisoformat(run["started"]) >= datetime.fromisoformat(scope["stabilized_utc"])
        require(after == (run["stage"] == "final"), name + " chronology")
    pg = {key for key, row in cases.items() if row["engine"] == "postgresql"}
    require(len(pg) == 1606 and history <= pg, "PostgreSQL coverage")
    for name, keys in (("all_hr", set(cases)), ("offline", set(cases) - pg), ("postgresql", pg),
                       ("earlier_1393", history), ("former_5934", set(baseline))):
        counts = report["summary"][name]
        final = sum(cases[k]["stage"] == "final" for k in keys)
        require(counts["passed"] == counts["collected"] == len(keys)
                and counts["after_stabilization"] == final
                and counts["during_stabilization"] == len(keys) - final, name)
    require(report["summary"]["repeats"] == repeats and len(extra) == report["summary"]["extra"],
            "Additional checks")
    require(report["release"]["phase13"] == "OPEN" and report["release"]["official_generation"] == "BLOCKED",
            "Incorrect release claim")
    print("Verified", revision, len(cases), "unique HR cases,", len(history), "historical IDs,",
          len(files), "project files. Phase 13 OPEN.")


if __name__ == "__main__":
    verify(*sys.argv[1:])

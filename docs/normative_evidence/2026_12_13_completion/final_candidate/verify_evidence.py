"""Verify the stored HR acceptance evidence against the identified Git tree.

Read only. No imports from ERP and no database, network, or Git writes.
"""
from collections import Counter
import csv
from hashlib import sha256
import io
import json
from pathlib import Path
import subprocess
import tarfile


HERE = Path(__file__).resolve().parent
PROJECT = HERE.parents[3]


def require(condition, reason):
    if not condition:
        raise ValueError(reason)


def checksum(data):
    return sha256(data).hexdigest()


def read_table(name):
    with (HERE / name).open(encoding="utf-8-sig", newline="") as stream:
        return list(csv.DictReader(stream))


def id_digest(values):
    return checksum("\n".join(sorted(values)).encode())


def main():
    report = json.loads((HERE / "acceptance.json").read_bytes())
    version = report["tested_commit"]
    require(len(version) == 40 and all(c in "0123456789abcdef" for c in version), "Invalid version")
    require(report["phase13"] == "OPEN" and report["approved_mappings"] == 0
            and report["official_generation"] == "BLOCKED", "Changed scope")
    index = (HERE / "source_files.json").read_bytes()
    require(checksum(index) == report["source_sha256"], "Source index mismatch")
    sources = json.loads(index)
    archive = subprocess.check_output(
        ["git", "archive", version, "app", "tests", "alembic", "scripts",
         "alembic.ini", "pytest.ini", "requirements.txt"], cwd=PROJECT)
    with tarfile.open(fileobj=io.BytesIO(archive)) as stream:
        seen = {item.name: checksum(stream.extractfile(item).read()) for item in stream if item.isfile()}
    require(seen == sources and len(seen) == report["source_file_count"], "Tested Git tree mismatch")
    baseline = report["baseline"]
    require(baseline == "ca411b5f439ea9bf17d6d0c29ae49676d7e90ac0", "Different baseline")
    tree = subprocess.check_output(
        ["git", "archive", baseline, "app", "tests", "alembic", "scripts",
         "alembic.ini", "pytest.ini", "requirements.txt"], cwd=PROJECT)
    with tarfile.open(fileobj=io.BytesIO(tree)) as stream:
        old = {item.name: checksum(stream.extractfile(item).read()) for item in stream if item.isfile()}
    differences = [dict(path=p, change="modified" if p in old else "added",
                        baseline_sha256=old.get(p, ""), candidate_sha256=sha)
                   for p, sha in sorted(sources.items()) if old.get(p) != sha]
    require(old.keys() <= sources.keys() and read_table("source_changes.csv") == differences,
            "Unexpected change from previous release")
    for name in ("cases.csv", "modules.csv", "field_replay.csv", "source_changes.csv"):
        require(checksum((HERE / name).read_bytes()) == report["proof_files"][name], name)
    rows = read_table("cases.csv")
    ids = {row["junit_id_sha256"] for row in rows}
    require(len(ids) == len(rows) == report["counts"]["PASS"] == 5934, "Missing or duplicate test IDs")
    require(id_digest(ids) == report["inventory_sha256"] == report["final_ids_sha256"], "Inventory changed")
    require(all(row["status"] == "PASS" for row in rows), "Nonpassing result")
    require(all(report["counts"][state] == 0 for state in ("FAIL", "ERROR", "SKIP")), "Nonpassing count")
    prior = {r["junit_id_sha256"] for r in rows if r["prior_group"] == "earlier_1393"}
    require(len(prior) == 1393 and report["carried_forward"] == 0 and
            id_digest(prior) == report["selected_prior_tests"]["id_set_sha256"], "Historic set differs")
    summary = report["selected_prior_tests"]
    other = {r["junit_id_sha256"] for r in rows if r["prior_group"] == "post_push_4461"}
    require(len(other) == 4461 and id_digest(other) == summary["prior_4461_sha256"]
            == "e05fc8ac0f1ce98b735f430218121ed3a5996106d4548a93f9e3c8679648d50f",
            "Published test set changed")
    require(checksum(("\n".join(sorted(other | prior)) + "\n").encode()) == summary["all_5854_sha256"]
            == "e89a9435610aadd76360d112026d0b1195654a68b2882cae76bd663e22cd45d1",
            "Historical collection mismatch")
    require(len([r for r in rows if r["prior_group"] == "new"]) == 80, "New tests changed")
    old_summary = HERE.parents[1] / "2026_11_27_completion/published_fields_20261213_01/ca411b5_verified.json"
    if old_summary.is_file():
        require(checksum(old_summary.read_bytes()) == summary["source_summary_sha256"], "Prior record changed")
        historical = json.loads(old_summary.read_bytes())
        require(historical["checked_commit"] == report["baseline"] and other == {
            k for g in historical["scripted_runs"].values() for k in g["cases_sha256"]
        }, "Historic jobs changed")
    modules = read_table("modules.csv")
    by_module = Counter(r["source_module"] for r in rows)
    require(len(modules) == len(by_module) == report["unique_modules"], "Unexpected module count")
    prior_modules = {row["source_module"] for row in rows if row["prior_group"] == "earlier_1393"}
    require(len(prior_modules) == summary["modules"] == 323 and sorted(
        p for p in prior_modules if old[p] != sources[p]) == summary["changed_test_modules"],
        "Prior module reconciliation failed")
    for row in modules:
        require(sources[row["path"]] == row["sha256"] and old.get(row["path"], "") == row["prior_file_sha256"]
                and by_module[row["path"]] == int(row["collected"]), row["path"])
    require({t["label"] for t in report["tests"]} == {row["run"] for row in rows}, "Unknown job")
    require(len(report["tests"]) == len(set(row["run"] for row in rows)), "Duplicate jobs")
    require(sum(job["counts"]["PASS"] for job in report["tests"] if job["environment"] != "offline")
            == report["isolated_db_cases"] == 1500, "Isolated regression mismatch")
    for job in report["tests"]:
        submitted = {r["junit_id_sha256"] for r in rows if r["run"] == job["label"]}
        require(job["ids_sha256"] == id_digest(submitted) and len(submitted) == job["counts"]["PASS"]
                and len(prior & submitted) == job["previous_1393"], job["label"])
    for stage in report["previous_nonpassing"]:
        require(all(item["key_sha256"] in ids for item in stage["invalid"]), "Unresolved prior result")
    fields = read_table("field_replay.csv")
    require(len({i["review_id"] for i in fields}) == len(fields) == 205, "Duplicate or missing fields")
    with (HERE.parent / "independent_review/field_review.csv").open(encoding="utf-8-sig") as file:
        candidates = {row["review_id"]: row for row in csv.DictReader(file)}
    require(set(candidates) == {row["review_id"] for row in fields}, "Candidate coverage mismatch")
    require(Counter(row["value_observed"] for row in fields) == {"yes": 202, "no": 3}, "Missing values")
    offline = {row["junit_id_sha256"] for row in rows if row["run"] == "last_units"}
    for field in fields:
        key = field["review_id"]
        links = set(field["exact_junit_ids_sha256"].split())
        original = set(field["baseline_case_ids"].split())
        compare = set(field["historical_omission_and_provenance_ids"].split())
        require(links and links <= ids - offline and original and original <= ids
                and field["approval"] == "PENDING_APPROVAL" and field["result"] == "PASS"
                and candidates[key]["candidate_sha256"] == field["candidate_sha256"]
                and not candidates[key]["decision"], key)
        if field["scenario"] == "HISTORICAL_4DF":
            require(len(compare) == 2 and compare <= ids - offline, key)
    additional = (HERE / "retained_4df.json").read_bytes()
    require(checksum(additional) == report["retained_4df_sha256"], "4DF review proof changed")
    replay = json.loads(additional)
    require(checksum((HERE / "replay_4df.py").read_bytes()) == replay["probe_sha256"]
            and replay["tested_commit"] == version and replay["final_attempt"]["cleanup"]
            and replay["final_attempt"]["counts"] == {"PASS": 4, "FAIL": 0, "ERROR": 0, "SKIP": 0},
            "Additional 4DF replay mismatch")
    actual = {(cell["review_id"], cell["action"], cell["sqlstate"]) for cell in replay["cases"]
              if cell["service"] == "RegulatoryArtifactError" and cell["saved"] is False}
    expected = set()
    for key in candidates:
        if key.startswith("4df:totals:"):
            expected.update(((key, "omit", "22P02"), (key, "kopeck", "P0001")))
        elif key.startswith(("4df:header:", "4df:rows:")):
            expected.add((key, "insert" if key.endswith("G07D") else "omit", "P0001"))
    require(actual == expected and len(actual) == len(replay["cases"]) == 40, "Incomplete XML replay")
    recovery_file = (HERE / "recovery_combined.json").read_bytes()
    require(checksum(recovery_file) == report["recovery_sha256"], "Combined evidence changed")
    recovery = json.loads(recovery_file)
    require(checksum((HERE / "replay_recovery.py").read_bytes()) == recovery["probe_sha256"]
            and recovery["tested_commit"] == version and recovery["final_attempt"]["cleanup"]
            and recovery["final_attempt"]["counts"] == {"PASS": 3, "FAIL": 0, "ERROR": 0, "SKIP": 0},
            "Combined recovery verification mismatch")
    schema = report["migration"]
    require(schema["before"] == schema["after"] and schema["xid_before"] == schema["xid_after"]
            and schema["status"] == "PASS" and schema["cleanup"], "Migration mismatch")
    require(checksum((HERE.parent / "independent_review/review_manifest.json").read_bytes())
            == report["review_manifest_sha256"], "Review manifest mismatch")
    directory = HERE / "archive_1df"
    manifest = (directory / "manifest.json").read_bytes()
    require(checksum(manifest) == report["archive_sha256"], "Historic manifest changed")
    files = json.loads(manifest)["files"]
    require({item["path"] for item in files} == {"Forma.xlsx", "Poryadok.docx", "Dodatok.doc"}
            and len(files) == 3, "Incomplete original form")
    for item in files:
        body = (directory / item["path"]).read_bytes()
        require(len(body) == item["bytes"] and checksum(body) == item["sha256"], item["path"])
    print("Validated inventory for", version, len(ids), "cases,", len(prior), "reruns, 205 pending decisions")


if __name__ == "__main__":
    main()

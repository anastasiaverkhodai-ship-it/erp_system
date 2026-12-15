"""Only an unambiguous successful run should pass the release checks."""
from pathlib import Path
import json
import xml.etree.ElementTree as ET

import pytest

from scripts import run_phase24_acceptance as runner


def test_new_environment_cannot_inherit_existing_database_or_credentials(tmp_path, monkeypatch):
    for name in ("PGHOST", "PGPORT", "PGSERVICE", "PGPASSWORD", "PGDATABASE", "PGUSER",
                 "JWT_SECRET", "ERP_TEST_OBSERVER_DATABASE_URL", "DATABASE_URL", "PYTEST_ADDOPTS"):
        monkeypatch.setenv(name, "existing")
    result = runner.environment(tmp_path / "source", tmp_path)
    assert not any(v == "existing" for v in result.values())
    assert result["DATABASE_URL"].endswith("@127.0.0.1:1/offline")
    assert result["HOME"] == str(tmp_path)
    assert "RUN_POSTGRES_E2E" not in result
    assert not any(k.startswith("PG") for k in result)


def test_release_has_no_optional_or_external_test_files():
    root = Path(__file__).resolve().parents[1]
    prior = json.loads((root / "docs/phase23_checks.json").read_text())["runs"]
    for mode in ("offline", "postgresql", "scenarios"):
        files = runner.selection(prior["offline" if mode == "offline" else "postgresql"], mode)
        assert len(files) == len(set(files)) and all((root / p).is_file() for p in files)
        assert set(runner.NEW_OFFLINE if mode == "offline" else runner.NEW_PG) <= set(files)
        if mode == "scenarios":
            assert not any("browser" in p for p in files)
    with pytest.raises(RuntimeError, match="Invalid test module"):
        runner.selection({"test_files": ["../other.py"]}, "postgresql")
    with pytest.raises(RuntimeError, match="Duplicate"):
        runner.selection({"test_files": ["tests/x.py"] * 2}, "offline")


def test_archive_rejects_non_object_arguments_before_git(tmp_path):
    with pytest.raises(RuntimeError, match="object ID"):
        runner.export_tree(tmp_path, "--remote=example.invalid")


def _suite(tmp_path, failure=None):
    suite = ET.Element("testsuite", errors="0", skipped="0", failures="0", tests="9")
    for path in runner.NEW_PG:
        for index in range(2):
            ET.SubElement(suite, "testcase", classname=runner.module(path), name=f"case{index}")
    case = ET.SubElement(suite, "testcase", classname="tests.baseline", name="check")
    if failure:
        ET.SubElement(case, failure)
    path = tmp_path / "tests.xml"
    ET.ElementTree(suite).write(path)
    return path, {"passed": 1, "ids_sha256": runner.digest(json.dumps([("tests.baseline", "check")]).encode())}


@pytest.mark.parametrize("tag", ["failure", "error", "skipped"])
def test_failed_or_skipped_cases_cannot_be_hidden_by_the_summary(tmp_path, tag):
    path, prior = _suite(tmp_path, tag)
    with pytest.raises(RuntimeError, match="JUnit"):
        runner.verify_cases(path, prior, "postgresql")


def test_unexpected_identity_missing_case_and_duplicate_are_rejected(tmp_path):
    path, prior = _suite(tmp_path)
    assert runner.verify_cases(path, prior, "postgresql")["passed"] == 9
    with pytest.raises(RuntimeError, match="drifted"):
        runner.verify_cases(path, dict(prior, ids_sha256="changed"), "postgresql")
    suite = ET.parse(path).getroot()
    suite.remove(suite[0])
    ET.ElementTree(suite).write(path)
    with pytest.raises(RuntimeError, match="two scenarios"):
        runner.verify_cases(path, prior, "postgresql")
    suite.append(suite[0])
    ET.ElementTree(suite).write(path)
    with pytest.raises(RuntimeError, match="duplicate"):
        runner.verify_cases(path, prior, "postgresql")

from pathlib import Path
from types import SimpleNamespace
import pytest

from scripts import run_phase24_acceptance as base
from scripts.release_recovery import check_private, normalize_trigger
from scripts.run_release_acceptance import check_extra


def test_varchar_array_cast_roundtrip_keeps_condition():
    old = "ANY ((ARRAY['approve'::character varying, 'withdraw'::character varying])::text[])"
    new = "ANY (ARRAY[('approve'::character varying)::text, ('withdraw'::character varying)::text])"
    assert normalize_trigger(old) == normalize_trigger(new)
    for altered in (old.replace("approve", "reject"), old.replace("ANY", "ALL"),
                    old.replace("::text[]", "::varchar[]"), old.replace("withdraw", "approve")):
        assert normalize_trigger(altered) != normalize_trigger(new)


@pytest.mark.parametrize("db,folder", [
    ("erp", "/tmp"), ("erp_r3_copy_0000000000000000", "127.0.0.1"),
    ("erp_r3_copy_0000000000000000", "/tmp"), ("erp_r3_copy_0123456789abcdefX", "localhost"),
])
def test_restore_refuses_unrelated_targets_before_any_query(db, folder):
    with pytest.raises(RuntimeError):
        check_private(SimpleNamespace(env=dict(PGDATABASE=db, PGHOST=folder)))


def test_empty_or_exposed_directory_is_not_a_private_server(tmp_path):
    folder = tmp_path.resolve() / "p13cluster_0123abcd"
    folder.mkdir(mode=0o700)
    env = dict(PGHOST=str(folder), PGDATABASE="erp_r3_copy_0123456789abcdef", PGUSER=base.OWNER,
               PGPORT=base.PORT, RUN_POSTGRES_E2E="1")
    (folder / f".s.PGSQL.{base.PORT}").touch(mode=0o600)
    with pytest.raises(RuntimeError, match="socket"):
        check_private(SimpleNamespace(env=env))
    folder.chmod(0o755)
    with pytest.raises(RuntimeError, match="directory"):
        check_private(SimpleNamespace(env=env))


@pytest.mark.parametrize("case", ["", "<error/>", "<failure/>", "<skipped/>", "duplicate", "wrong_module"])
def test_acceptance_rejects_bad_evidence(tmp_path, case):
    path = tmp_path / "report.xml"
    child = "" if case in ("duplicate", "wrong_module") else case
    row = f'<testcase classname="tests.test_release_setup" name="test_install">{child}</testcase>'
    rows = "" if not case else row * (2 if case == "duplicate" else 1)
    if case == "wrong_module":
        rows = rows.replace("release_setup", "release_server")
    path.write_text(f'<testsuite tests="{rows.count("<testcase")}" failures="0" errors="0" skipped="0">'
                    f'{rows}</testsuite>')
    with pytest.raises(RuntimeError):
        check_extra(path, ["tests/test_release_setup.py"])


def test_acceptance_does_not_load_env_or_edit_legacy_harness():
    root = Path(__file__).resolve().parents[1]
    sql = (root / "scripts/release_pilot.sql").read_text()
    assert "current_setting('listen_addresses')" in sql and "current_database() !~" in sql
    assert "EXISTS (SELECT FROM public.users)" in sql and "EXISTS (SELECT FROM public.companies)" in sql
    assert all(keyword not in sql.upper() for keyword in ("GRANT ALL", "GRANT DELETE", "GRANT TRUNCATE",
                                                         "ALTER ROLE", "WITH GRANT OPTION"))
    assert not any(key in base.environment(root, root) for key in ("PGHOST", "PGUSER", "PGPASSWORD"))
    for name in ("release_progress", "release_operations", "release_install", "release_acceptance",
                 "release_rules", "release_training", "release_setup", "release_server"):
        assert (root / "docs" / (name + ".md")).stat().st_size > 250


def test_subtests_are_reconciled_separately(tmp_path):
    path = tmp_path / "report.xml"
    path.write_text('<testsuite tests="3" failures="0" errors="0" skipped="0">'
                    '<testcase classname="tests.test_release_install.PilotInstall" name="test_pinned_runtime"/>'
                    '</testsuite>')
    files = ["tests/test_release_install.py"]
    assert check_extra(path, files, 2)["passed"] == 1
    for incorrect in (0, 1, 3):
        with pytest.raises(RuntimeError):
            check_extra(path, files, incorrect)

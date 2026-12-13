"""Only validate addresses here. Real sockets are exercised by migrated E2Es."""
import pytest
from sqlalchemy.engine import URL

from payroll_migrated_evidence_fixtures import require_private_socket


@pytest.mark.parametrize("defect", [
    "network_host", "query_override", "foreign_owner", "wrong_path", "other_database",
    "wrong_database_name", "public_directory", "symlink_directory", "ordinary_file",
    "wrong_observer_port", "password", "tests_disabled",
])
def test_private_fixture_refuses_misdirected_urls_before_opening_connections(tmp_path, monkeypatch, defect):
    directory = tmp_path.resolve() / "p13cluster_98765432"
    directory.mkdir(mode=0o700)
    path = directory
    if defect == "symlink_directory":
        path = tmp_path.resolve() / "p13cluster_12345678"
        path.symlink_to(directory, target_is_directory=True)
    if defect == "public_directory":
        directory.chmod(0o755)
    name = "erp_r3_copy_0000000000000001" if defect != "wrong_database_name" else "unexpected"
    for key, value in dict(RUN_POSTGRES_E2E="1", PGHOST=str(path), PGPORT="55437",
                           PGUSER="anastasia", PGDATABASE=name).items():
        monkeypatch.setenv(key, value)
    runtime = URL.create("postgresql+asyncpg", username="erp_user", database=name,
                         query={"host": str(path), "port": "55437"})
    if defect == "query_override":
        runtime = runtime.update_query_dict({"options": "untrusted"})
    elif defect == "network_host":
        runtime = runtime.set(host="127.0.0.1")
    elif defect == "password":
        runtime = runtime.set(password="synthetic")
    elif defect == "tests_disabled":
        monkeypatch.setenv("RUN_POSTGRES_E2E", "0")
    elif defect == "wrong_path":
        monkeypatch.setenv("PGHOST", str(tmp_path.resolve()))
    owner = runtime.set(username="anastasia")
    if defect == "other_database":
        owner = owner.set(database="erp_r3_copy_0000000000000002")
    elif defect == "foreign_owner":
        owner = owner.set(username="erp_user")
    elif defect == "wrong_observer_port":
        owner = owner.update_query_dict({"port": "5432"})
    (directory / ".s.PGSQL.55437").touch(mode=0o600)
    if defect != "ordinary_file":
        # A bad scope or transport must fail before even consulting the
        # socket entry. Otherwise the ordinary file would mask the defect.
        def unexpected_lookup(path):
            pytest.fail("Unsafe URL reached socket inspection")
        monkeypatch.setattr(type(directory), "lstat", unexpected_lookup)
    with pytest.raises(AssertionError):
        require_private_socket(runtime, owner)

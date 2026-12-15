"""One private PostgreSQL 16 cluster for the desktop launcher, never an existing DSN."""

import json
import os
from pathlib import Path
import re
import secrets
import stat
import subprocess as sp
import sys
import tempfile
from urllib.parse import urlencode

from app.release import migration_head, private_directory

_SOURCE = Path(__file__).resolve().parents[1]
_PORT = "55439"
_ADMIN, _SETUP, _RUNTIME = "erp_bootstrap", "erp_installer", "erp_user"
_HEAD = "p21ex261214"


def _require(ok):
    if not ok:
        raise RuntimeError("Unverified ERP installation")


class LocalDB:
    """The launcher serializes calls. Keep the entire private root across upgrades."""

    database = "erp_workspace"

    def __init__(self, root: Path, pg_bin: Path):
        private_directory(root)
        self.directory = root / "cluster"
        self.data = self.directory / "pg"
        self.marker = self.directory / "instance.json"
        self.bin = Path(pg_bin).resolve(strict=True)
        self.keys = {}
        # A Unix socket must fit in sockaddr_un. Disallow list delimiters,
        # configuration escapes and pg_ctl shell metacharacters.
        _require(len(os.fsencode(self.directory / (".s.PGSQL." + _PORT))) < 104
                 and re.fullmatch(r"[\w./ +()-]+", str(self.directory)))
        self.env = dict(PATH="/usr/bin:/bin", LC_ALL="C", HOME=str(self.directory),
                        PGUSER=_ADMIN, PGHOST=str(self.directory), PGPORT=_PORT,
                        PGPASSFILE="/dev/null", PGCONNECT_TIMEOUT="4")

    def _run(self, *args, data="", env=None, timeout=100, success=(0,)):
        result = sp.run(args, cwd=_SOURCE, env=env or self.env, input=data, encoding="utf-8",
                        capture_output=True, timeout=timeout)
        if result.returncode not in success:
            raise RuntimeError("Local database operation failed: " + Path(args[0]).name)
        return result.stdout.strip()

    def _sql(self, query, database="postgres"):
        return self._run(self.bin / "psql", "-X", "-w", "-qAt", "-v", "ON_ERROR_STOP=1",
                         "-d", database, data=query, env={**self.env, "PGPASSWORD": self.keys[_ADMIN]})

    def _url(self, role):
        query = urlencode({"host": str(self.directory), "port": _PORT})
        return f"postgresql+asyncpg://{role}:{self.keys[role]}@/{self.database}?{query}"

    def url(self, owner=False):
        return self._url(_SETUP if owner else _RUNTIME)

    def _save(self, phase, directory=None):
        target = directory or self.directory
        record = dict(phase=phase, keys=self.keys, identity=self.identity)
        with tempfile.NamedTemporaryFile(mode="w", dir=target, delete=False) as f:
            json.dump(record, f)
            f.flush()
            os.fsync(f.fileno())
        os.replace(f.name, target / self.marker.name)

    def _new(self, directory=None):
        target = directory or self.directory
        # Write the identity before moving a complete cluster into place.
        # An interrupted initdb never results in reinitializing existing data.
        self.keys = {role: secrets.token_hex(32) for role in (_ADMIN, _SETUP, _RUNTIME)}
        with tempfile.NamedTemporaryFile(mode="w", dir=target) as secret:
            secret.write(self.keys[_ADMIN] + "\n")
            secret.flush()
            self._run(self.bin / "initdb", "-D", target / "pg", "--no-instructions", "--data-checksums",
                      "--auth-local=scram-sha-256", "--auth-host=reject", "--username=" + _ADMIN,
                      "--pwfile=" + secret.name, "--encoding=UTF8", "--locale=C",
                      "-c", "listen_addresses=", "-c", "unix_socket_permissions=0700",
                      "-c", f"unix_socket_directories={self.directory}", "-c", f"port={_PORT}",
                      "-c", "max_locks_per_transaction=192", "-c", "log_min_error_statement=panic",
                      "-c", "log_parameter_max_length_on_error=0")
        self.identity = self._identity(target / "pg")
        self._save("new", target)

    def _identity(self, path=None):
        data = path or self.data
        private_directory(data)
        output = self._run(self.bin / "pg_controldata", data)
        match = re.search(r"^Database system identifier:\s+([0-9]+)$", output, re.MULTILINE)
        _require(match)
        return match[1]

    def _load(self):
        private_directory(self.directory)
        info = self.marker.lstat()
        _require(stat.S_ISREG(info.st_mode) and info.st_uid == os.geteuid()
                 and stat.S_IMODE(info.st_mode) == 0o600 and info.st_nlink == 1)
        record = json.loads(self.marker.read_text(encoding="utf-8"))
        self.keys = record["keys"]
        _require(set(self.keys) == {_ADMIN, _SETUP, _RUNTIME}
                 and all(re.fullmatch(r"[a-f0-9]{64}", v) for v in self.keys.values()))
        self.identity = self._identity()
        _require(self.identity == record["identity"] and record["phase"] in ("new", "ready"))
        return record["phase"]

    def _verify(self):
        actual = self._sql("""
            SELECT current_user, current_setting('data_directory'), current_setting('listen_addresses'),
                   current_setting('unix_socket_directories'), inet_server_addr() IS NULL,
                   (pg_control_system()).system_identifier, current_setting('server_version_num')::int/10000
        """)
        _require(actual == f"{_ADMIN}|{self.data}||{self.directory}|t|{self.identity}|16")

    def _running(self):
        rc = sp.run([self.bin / "pg_ctl", "-D", self.data, "status"], cwd=_SOURCE, env=self.env,
                    capture_output=True, timeout=8).returncode
        _require(rc in (0, 3))
        return rc == 0

    def _install(self):
        if not self._sql("SELECT 1 FROM pg_roles WHERE rolname='erp_user'"):
            self._sql(f"""
                BEGIN;
                CREATE ROLE erp_user LOGIN NOINHERIT NOSUPERUSER NOCREATEDB NOCREATEROLE
                    NOBYPASSRLS PASSWORD '{self.keys[_RUNTIME]}';
                CREATE ROLE erp_installer LOGIN NOINHERIT NOSUPERUSER NOCREATEDB NOCREATEROLE
                    NOBYPASSRLS PASSWORD '{self.keys[_SETUP]}';
                CREATE ROLE erp_snapshot_owner NOLOGIN;
                CREATE ROLE erp_receipt_reader NOLOGIN;
                COMMIT;
            """)
        if not self._sql("SELECT 1 FROM pg_database WHERE datname='erp_workspace'"):
            self._sql("CREATE DATABASE erp_workspace TEMPLATE template0;")
        # No generic DATABASE_URL, PG* settings, project .env or user site packages.
        env = {**self.env, "DATABASE_URL": self.url(), "ERP_MIGRATION_DATABASE_URL": self._url(_ADMIN),
               "ERP_RELEASE_PROFILE": "pilot", "JWT_SECRET": secrets.token_urlsafe(48)}
        env.pop("PGUSER")
        self._run(sys.executable, "-sB", "-m", "alembic", "upgrade", _HEAD, env=env, timeout=300)
        self._sql(Path(__file__).with_suffix(".sql").read_text(encoding="utf-8"), self.database)
        self._save("ready")

    def prepare(self):
        _require(migration_head() == _HEAD and
                 self._run(self.bin / "pg_ctl", "--version").startswith("pg_ctl (PostgreSQL) 16."))
        if not self.directory.exists():
            private_directory(self.directory.parent)
            staged = Path(tempfile.mkdtemp(prefix=".initial-", dir=self.directory.parent))
            self._new(staged)
            _require(not os.path.lexists(self.directory))
            staged.rename(self.directory)
        phase = self._load()
        if not self._running():
            # Check before startup as well as over the authenticated socket.
            for option, expected in (("listen_addresses", ""), ("data_directory", str(self.data)),
                                     ("unix_socket_directories", str(self.directory)), ("port", _PORT)):
                _require(self._run(self.bin / "postgres", "-D", self.data, "-C", option) == expected)
            self._run(self.bin / "pg_ctl", "-D", self.data, "-l", os.devnull, "-w", "start")
        self._verify()
        if phase == "new":
            self._install()
        self.configured()

    def configured(self):
        self._verify()
        result = self._sql("""
            SELECT (SELECT version_num FROM public.alembic_version),
                   EXISTS(SELECT FROM public.users), EXISTS(SELECT FROM public.companies),
                   EXISTS(SELECT FROM public.user_companies uc
                          JOIN public.user_company_roles r USING (user_id, company_id)
                          JOIN public.roles ro ON ro.id=r.role_id WHERE ro.name='admin')
        """, self.database)
        _require(result in (_HEAD + "|t|t|t", _HEAD + "|f|f|f"))
        return result.endswith("|t|t|t")

    def stop(self):
        if self.marker.exists():
            self._load()
            if self._running():
                self._verify()
                self._run(self.bin / "pg_ctl", "-D", self.data, "-m", "fast", "-w", "stop")

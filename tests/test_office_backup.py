"""Synthetic only. Physical PG16 recovery in a different, socket-only Office."""
import asyncio
from contextlib import contextmanager
import hashlib
import json
import os
from pathlib import Path
import secrets
import select
import shutil
import stat
import subprocess as sp
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import httpx

from scripts import office_backup as backup
from scripts.first_db import LocalDB
from scripts.first_demo import DemoDB
from scripts.first_run import local_env
from scripts.release_recovery import fingerprint
from scripts.release_setup import load_profile, provision

ROOT = Path(__file__).resolve().parents[1]


def snapshot(db):
    return fingerprint(SimpleNamespace(sql=lambda label, query: db._sql(query, db.database)))


@contextmanager
def client(db):
    env = dict(local_env(db.directory.parent), DATABASE_URL=db.url(), ERP_DESKTOP_SPACE="office")
    with sp.Popen([sys.executable, "-B", "-s", "-m", "scripts.release_server", "--port", "0"],
                  cwd=ROOT, stdin=sp.DEVNULL, stdout=sp.PIPE, stderr=sp.DEVNULL, env=env) as process:
        try:
            if not select.select([process.stdout], [], [], 40)[0]:
                raise TimeoutError("Test server timeout")
            state = json.loads(process.stdout.readline())
            if state["status"] != "listening":
                raise RuntimeError("Test server unavailable")
            with httpx.Client(base_url=f"http://127.0.0.1:{state['port']}/api/v1/",
                              trust_env=False, timeout=30) as session:
                yield session
        finally:
            process.terminate()
            process.wait(timeout=30)


class OfficeBackup(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.root = Path(tempfile.mkdtemp(prefix="office check ", dir="/tmp")).resolve()

        def cleanup():
            if not any(cls.root.rglob("postmaster.pid")):
                shutil.rmtree(cls.root)
        cls.addClassCleanup(cleanup)
        cls.office = cls.root / "Office"
        cls.office.mkdir(mode=0o700)
        cls.db = LocalDB(cls.office, Path(shutil.which("pg_ctl") or "/opt/homebrew/bin/pg_ctl").parent)
        cls.addClassCleanup(cls.db.stop)
        cls.db.prepare()
        cls.folder = cls.office / "Backups"
        cls.key = cls.office / "recovery.key"
        if cls.db.configured() or backup.backup_status(cls.db)["count"] != 0:
            raise RuntimeError("Expected new cluster")
        try:
            backup.make_backup(cls.db)
        except backup.BackupError:
            pass
        else:
            raise AssertionError("Unexpected empty database backup")
        cls.password = secrets.token_urlsafe(27)
        with patch.dict(os.environ, local_env(cls.office), clear=True):
            profile = load_profile(ROOT / "docs/release_setup.example.json")
            profile.products = []
            profile.warehouses = []
            profile.counterparties = []
            asyncio.run(provision(profile, cls.password, cls.db.url(owner=True), cls.db.database))
        cls.email = profile.owner.email
        with client(cls.db) as api:
            login = api.post("auth/login", json=dict(email=cls.email, password=cls.password))
            api.headers["Authorization"] = "Bearer " + login.json()["access_token"]
            cls.company = api.get("companies/").json()[0]["id"]
            cls.path = f"companies/{cls.company}/products"
            reply = api.post(cls.path, json=dict(name="Тестовий товар", sku="ZZ-1", base_uom_code="pcs"))
            if not reply.is_success:
                raise RuntimeError("Source write failed")
        cls.before = snapshot(cls.db)
        cls.info = backup.make_backup(cls.db)
        cls.archive = cls.folder / cls.info["filename"]

    def test_authenticated_and_private(self):
        self.assertEqual(self.info["count"], 1)
        self.assertEqual(backup.backup_status(self.db), self.info)
        self.assertEqual(stat.S_IMODE(self.folder.stat().st_mode), 0o700)
        for path in (self.key, self.archive):
            self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)
        raw = self.archive.read_bytes()
        self.assertEqual(len(raw), self.info["bytes"])
        self.assertEqual(hashlib.sha256(raw).hexdigest(), self.info["sha256"])
        self.assertFalse(any(value in raw for value in (self.key.read_bytes(), self.password.encode(),
                                                        self.email.encode(), self.db.url().encode())))
        self.assertEqual([self.archive], list(self.folder.iterdir()))

    def test_corruption_and_wrong_key_rejected_before_extraction(self):
        altered = self.root / "invalid.erpbackup"
        with backup._new_file(altered) as out:
            data = bytearray(self.archive.read_bytes())
            data[len(data) // 2] ^= 1
            out.write(data)
        wrong = self.root / "wrong.key"
        with backup._new_file(wrong) as out:
            out.write(secrets.token_bytes(32))
        target = self.root / "No restore"
        target.mkdir(mode=0o700)
        with patch.object(backup, "_unpack", side_effect=AssertionError) as unpack:
            for file, key in ((altered, self.key), (self.archive, wrong)):
                with self.assertRaises(backup.BackupError):
                    backup.restore_backup(file, key, target / "Office", self.db.bin)
                self.assertFalse(any(target.iterdir()))
            unpack.assert_not_called()

    def test_busy_or_low_disk_preserves_archive(self):
        with backup._exclusive(self.folder):
            with self.assertRaises(backup.BackupBusy):
                backup.make_backup(self.db)
        with patch.object(shutil, "disk_usage", return_value=SimpleNamespace(free=0)):
            with self.assertRaisesRegex(backup.BackupError, "low_space"):
                backup.make_backup(self.db)
        self.assertEqual(self.info, backup.backup_status(self.db))

    def test_demo_and_misdirected_office_rejected(self):
        other = self.root / "Demo"
        other.mkdir(mode=0o700)
        for cls in (LocalDB, DemoDB):
            with self.assertRaisesRegex(backup.BackupError, "wrong_installation"):
                backup.make_backup(cls(other, self.db.bin))
        self.assertFalse(any(other.iterdir()))
        with patch.object(self.db, "identity", "0"):
            with self.assertRaisesRegex(backup.BackupError, "wrong_installation"):
                backup.make_backup(self.db)

    def test_failed_verification_never_publishes(self):
        with patch.object(backup, "_verify_pg", side_effect=RuntimeError(self.password)):
            with self.assertRaisesRegex(backup.BackupError, "^creation_failed$"):
                backup.make_backup(self.db)
        self.assertEqual([self.archive], list(self.folder.iterdir()))
        self.assertEqual(self.info, backup.backup_status(self.db))

    def test_key_and_directory_permissions(self):
        try:
            self.key.chmod(0o644)
            with self.assertRaises(backup.BackupError):
                backup.make_backup(self.db)
        finally:
            self.key.chmod(0o600)
        try:
            self.folder.chmod(0o755)
            with self.assertRaises(backup.BackupError):
                backup.backup_status(self.db)
        finally:
            self.folder.chmod(0o700)

    def test_missing_key_never_replaced(self):
        temporarily = self.root / "separate.key"
        self.key.rename(temporarily)
        try:
            with self.assertRaisesRegex(backup.BackupError, "missing_key"):
                backup.make_backup(self.db)
            self.assertFalse(self.key.exists())
        finally:
            temporarily.rename(self.key)

    def test_relabelled_copy_not_counted_as_recent_success(self):
        later = self.folder / "office-20990101T000000000000Z-001122334455.erpbackup"
        shutil.copy(self.archive, later)
        try:
            with self.assertRaises(backup.BackupError):
                backup.backup_status(self.db)
        finally:
            later.unlink()

    def test_archive_path_redirect_rejected(self):
        target = self.root / "other"
        target.mkdir(mode=0o700)
        moved = self.root / "preserved"
        self.folder.rename(moved)
        try:
            self.folder.symlink_to(target, target_is_directory=True)
            with self.assertRaises(backup.BackupError):
                backup.make_backup(self.db)
            self.assertFalse(any(target.iterdir()))
        finally:
            if self.folder.is_symlink():
                self.folder.unlink()
            moved.rename(self.folder)

    def test_overwrite_rejected(self):
        with self.assertRaisesRegex(backup.BackupError, "new_destination_required"):
            backup.restore_backup(self.archive, self.key, self.office, self.db.bin)
        self.assertTrue(self.db.configured())

    def test_restore_roles_history_and_login(self):
        dest = self.root / "Recovery"
        dest.mkdir(mode=0o700)
        status = backup.main(["--archive", str(self.archive), "--key-file", str(self.key),
                              "--destination", str(dest / "Office")])
        self.assertEqual(status, 0)
        recovered = LocalDB(dest / "Office", self.db.bin)
        self.assertFalse(recovered._running())
        try:
            recovered.prepare()
            self.assertNotEqual(recovered.directory, self.db.directory)
            self.assertTrue(recovered.configured())
            self.assertEqual(self.before, snapshot(recovered))
            with client(recovered) as api:
                bad = api.post("auth/login", json=dict(email=self.email, password=secrets.token_urlsafe(27)))
                self.assertEqual(bad.status_code, 401)
                login = api.post("auth/login", json=dict(email=self.email, password=self.password))
                self.assertEqual(login.status_code, 200)
                api.headers["Authorization"] = "Bearer " + login.json()["access_token"]
                self.assertEqual([p["sku"] for p in api.get(self.path).json()], ["ZZ-1"])
                self.assertEqual(api.get(f"companies/{self.company + 1}").status_code, 403)
                self.assertTrue(api.post(self.path, json=dict(name="Ще один", sku="ZZ-2",
                                                              base_uom_code="pcs")).is_success)
            self.assertEqual(self.before, snapshot(self.db))
            self.assertNotEqual(self.before, snapshot(recovered))
            recovered.stop()
            recovered.prepare()
            self.assertEqual(recovered._sql("SELECT count(*) FROM products", recovered.database), "2")
            self.assertEqual(self.db._sql("SELECT count(*) FROM products", self.db.database), "1")
            first = backup.make_backup(recovered)
            second = backup.make_backup(recovered)
            self.assertNotEqual(first["filename"], second["filename"])
            self.assertEqual(second, backup.backup_status(recovered))
            self.assertEqual(second["count"], 2)
            self.assertEqual(first["sha256"], hashlib.sha256(
                (dest / "Office" / "Backups" / first["filename"]).read_bytes()).hexdigest())
        finally:
            recovered.stop()

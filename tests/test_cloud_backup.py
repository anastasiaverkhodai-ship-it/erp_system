"""Small persistent volume, separate raw staging and authenticated recovery on private PG16."""
import asyncio
import os
from pathlib import Path
import secrets
import shutil
import stat
import tempfile
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from scripts import office_backup as backup
from scripts.first_db import LocalDB
from scripts.first_run import local_env
from scripts.release_setup import load_profile, provision
from tests.test_office_backup import ROOT, snapshot


@pytest.fixture(scope="module")
def office():
    folder = Path(tempfile.mkdtemp(prefix="cloud-backup-", dir="/tmp")).resolve()
    root = folder / "Office"
    root.mkdir(mode=0o700)
    db = LocalDB(root, Path(shutil.which("pg_ctl")).parent)
    try:
        db.prepare()
        with patch.dict(os.environ, local_env(root), clear=True):
            profile = load_profile(ROOT / "docs/release_setup.example.json")
            profile.products = []
            profile.warehouses = []
            profile.counterparties = []
            asyncio.run(provision(profile, secrets.token_urlsafe(27), db.url(owner=True),
                                  db.database, office=True))
        yield db
    finally:
        db.stop()
        if not any(folder.rglob("postmaster.pid")):
            shutil.rmtree(folder)


def test_separate_scratch_volume_restore(office, monkeypatch):
    root = office.directory.parent
    folder = root / "Backups"
    monkeypatch.setenv("ERP_TEAM_CLOUD", "1")
    original = snapshot(office)
    seal = backup._seal
    disk = shutil.disk_usage
    stages = []

    def usage(path):
        # Enough for a sealed copy plus reserve, too small for raw staging plus reserve.
        if Path(path).is_relative_to(root):
            return SimpleNamespace(free=320 * backup._BLOCK)
        return disk(path)

    def verify_stage(directory, *args):
        stage = directory.parent
        assert stage.parent == Path("/tmp").resolve()
        assert stat.S_IMODE(stage.stat().st_mode) == 0o700
        assert (directory / "pg" / "backup_manifest").is_file()
        assert not list(root.glob(".staging-*"))
        stages.append(stage)
        seal(directory, *args)

    with patch.object(backup, "_seal", side_effect=verify_stage), patch.object(shutil, "disk_usage", usage):
        info = backup.make_backup(office)
    assert len(stages) == 1 and not stages[0].exists()
    assert info == backup.backup_status(office)
    archive = folder / info["filename"]
    assert list(folder.iterdir()) == [archive]
    assert stat.S_IMODE(archive.stat().st_mode) == 0o600

    destination = root.parent / "check"
    destination.mkdir(mode=0o700)
    restored = backup.restore_backup(archive, root / "recovery.key", destination / "Office", office.bin)
    try:
        restored.prepare()
        assert snapshot(restored) == original == snapshot(office)
    finally:
        restored.stop()


def test_no_publish_on_volume_failure(office, monkeypatch):
    root = office.directory.parent
    folder = root / "Backups"
    monkeypatch.setenv("ERP_TEAM_CLOUD", "1")
    before = backup.make_backup(office)
    existing = set(folder.iterdir())
    archive = folder / before["filename"]
    key = backup._key(root / "recovery.key")
    details, identity, _ = backup._authenticate(archive, key)
    final = folder / "must-not-be-published.erpbackup"

    def publish():
        backup._publish_cloud(archive, final, key, details, identity)

    free = 256 * backup._BLOCK + details["bytes"] - 1
    with patch.object(shutil, "disk_usage", return_value=SimpleNamespace(free=free)):
        with pytest.raises(backup.BackupError, match="low_space"):
            publish()
    with patch.object(shutil, "copyfileobj", return_value=None):
        with pytest.raises(backup.BackupError):
            publish()
    with patch.object(os, "fsync", side_effect=OSError):
        with pytest.raises(OSError):
            publish()
    assert set(folder.iterdir()) == existing
    assert backup.backup_status(office) == before

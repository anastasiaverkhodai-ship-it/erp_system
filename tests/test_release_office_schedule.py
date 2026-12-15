"""No real cluster or socket required for time, failure and IPC policy checks."""
from datetime import datetime, timedelta, timezone
from io import BytesIO
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from scripts import office_backup
from scripts.office_schedule import OfficeSchedule, due


@pytest.fixture
def job(tmp_path):
    root = tmp_path.resolve() / "Office"
    root.mkdir(mode=0o700)
    return OfficeSchedule(SimpleNamespace(directory=root / "cluster", database="erp_workspace"))


def state():
    return dict(count=1, last_at=datetime.now(timezone.utc).isoformat(), bytes=100, filename="copy",
                sha256="d" * 64, private="must never be on the wire")


def test_boundary():
    now = datetime.now(timezone.utc)
    assert due({}, now)
    assert due({"last_at": (now - timedelta(days=1)).isoformat()}, now)
    assert not due({"last_at": (now - timedelta(days=1, microseconds=-1)).isoformat()}, now)
    assert due({"last_at": (now + timedelta(seconds=2)).isoformat()}, now)


def test_failed_backup_is_retried_on_restart(job, monkeypatch):
    make = Mock(side_effect=OSError("sensitive"))
    monkeypatch.setattr(office_backup, "make_backup", make)
    monkeypatch.setattr(office_backup, "backup_status", Mock(return_value=state()))
    assert not job.execute("scheduled")["failed"]
    make.assert_not_called()
    assert job.execute("before") == {"ok": False, "failed": True}
    assert job.failure_file.is_file() and job.execute("status")["failed"]
    again = OfficeSchedule(job.db)
    again.failed = again.failure_file.exists()
    make.side_effect = None
    make.return_value = state()
    response = again.execute("scheduled")
    assert make.call_count == 2 and not job.failure_file.exists()
    assert response["ok"] and not response["failed"] and "private" not in response
    assert datetime.fromisoformat(response["next_at"]) - datetime.fromisoformat(
        response["last_at"]) == timedelta(days=1)


def test_first_launch_and_shutdown_drain(job, monkeypatch):
    make = Mock(return_value=state())
    monkeypatch.setattr(office_backup, "backup_status", Mock(return_value=dict(last_at=None)))
    monkeypatch.setattr(office_backup, "make_backup", make)
    job.stop_event.set()
    job.worker()
    make.assert_called_once_with(job.db)
    monkeypatch.setattr(office_backup, "backup_status", Mock(return_value=state()))
    assert job.execute("after")["ok"]
    job.worker()
    assert make.call_count == 2 and not job.pending


@pytest.mark.parametrize("line", [b"wrong manual", b"* scheduled", b"* /tmp/other", b"* manual extra"])
def test_private_channel(job, line):
    job.execute = Mock()
    client = Mock()
    client.makefile.return_value = BytesIO(line.replace(b"*", job.ticket.encode()) + b"\n")
    job.handle(client)
    client.sendall.assert_not_called()
    job.execute.assert_not_called()


def test_never_demo(job):
    job.db.database = "demo"
    with pytest.raises(RuntimeError, match="office database"):
        job.start()
    assert not job.socket_path.exists()

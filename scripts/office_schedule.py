"""Backup jobs live in the desktop launcher, never in the HTTP database role."""
from datetime import datetime, timedelta, timezone
import hmac
import json
import secrets
import socket
import threading
import time

from app.release import private_directory

INTERVAL = timedelta(days=1)
RETRY_SECONDS = 900


def due(status, now):
    last = status.get("last_at")
    if last is None:
        return True
    when = datetime.fromisoformat(last)
    return when > now or now - when >= INTERVAL


class OfficeSchedule:
    """One serialized worker. No arbitrary paths, shell commands or archive bytes on IPC."""
    def __init__(self, db):
        self.db = db
        self.root = db.directory.parent
        self.socket_path = self.root / (".b" + secrets.token_hex(6))
        self.ticket = secrets.token_hex(32)
        self.stop_event = threading.Event()
        self.thread = None
        self.failed = False
        self.failure_file = self.root / ".backup-failed"
        self.pending = False

    def start(self):
        if self.thread is None:
            private_directory(self.root)
            if self.root.name != "Office" or self.db.database != "erp_workspace":
                raise RuntimeError("Not an office database")
            self.failed = self.failure_file.exists()
            self.listener = socket.socket(socket.AF_UNIX)
            self.listener.bind(str(self.socket_path))
            self.socket_path.chmod(0o600)
            self.inode = self.socket_path.lstat().st_ino
            self.listener.listen(8)
            self.listener.settimeout(0.5)
            self.thread = threading.Thread(target=self.worker, name="Office copies", daemon=True)
            self.thread.start()
        return dict(ERP_BACKUP_SOCKET=str(self.socket_path), ERP_BACKUP_TICKET=self.ticket)

    def close(self):
        if self.thread is None:
            return
        self.stop_event.set()
        self.thread.join()
        self.listener.close()
        if self.socket_path.exists() and self.socket_path.lstat().st_ino == self.inode:
            self.socket_path.unlink()
        self.thread = None

    def execute(self, action):
        from scripts.office_backup import backup_status, make_backup
        if action == "after":
            self.pending = True
            return {"ok": True}
        try:
            if action == "status":
                state = backup_status(self.db)
            elif action == "scheduled":
                state = backup_status(self.db)
                if self.failed or due(state, datetime.now(timezone.utc)):
                    state = make_backup(self.db)
            elif action in ("manual", "before"):
                state = make_backup(self.db)
            else:
                return {"ok": False}
            if action != "status":
                self.failure_file.unlink(missing_ok=True)
                self.failed = False
            public = {k:state[k] for k in ("count", "bytes", "last_at", "filename", "sha256")}
            last = public["last_at"]
            public.update(ok=True, failed=self.failed, next_at=(
                (datetime.fromisoformat(last) + INTERVAL).isoformat() if last else None))
            return public
        except Exception:
            self.failed = True
            try:
                self.failure_file.touch(mode=0o600, exist_ok=False)
            except OSError:
                pass
            return {"ok": False, "failed": True}

    def handle(self, client):
        client.settimeout(3)
        data = client.makefile("rb").readline(192)
        auth, _, command = data.rstrip(b"\n").partition(b" ")
        if not hmac.compare_digest(self.ticket.encode(), auth):
            return
        if command in (b"status", b"before", b"after", b"manual"):
            result = self.execute(command.decode("ascii"))
            client.sendall(json.dumps(result).encode() + b"\n")

    def worker(self):
        check = 0
        while True:
            if self.pending:
                self.pending = False
                self.execute("manual")
            if time.monotonic() >= check:
                self.execute("scheduled")
                check = time.monotonic() + (RETRY_SECONDS if self.failed else 300)
            if self.stop_event.is_set():
                break
            try:
                client, _ = self.listener.accept()
                with client:
                    self.handle(client)
            except OSError:
                continue

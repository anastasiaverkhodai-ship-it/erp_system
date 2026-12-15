"""Start the local pilot with python -m scripts.release_server from the ERP project root."""
import argparse
import asyncio
from contextlib import contextmanager
import json
import logging
import os
from pathlib import Path
import signal
import socket
import sys

import uvicorn

from app.release import Pilot, ReleaseError, diagnose, migration_head, private_directory, validate_environment


class _Parser(argparse.ArgumentParser):
    def error(self, message):
        raise ReleaseError("invalid_arguments")


def arguments(argv):
    parser = _Parser(description="Перевірка або локальний запуск пілотної ERP.", allow_abbrev=False)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--check", action="store_true", help="Перевірити готовність і завершити роботу.")
    mode.add_argument("--socket", type=Path, help="Новий Unix-сокет у приватному каталозі.")
    mode.add_argument("--port", type=int, default=8765, help="Порт 127.0.0.1. Значення 0 обирає вільний порт.")
    args = parser.parse_args(argv)
    if not 0 <= args.port <= 65535:
        raise ReleaseError("invalid_arguments")
    return args


def emit(**data):
    print(json.dumps(data), flush=True)


class _SafeEvents(logging.Formatter):
    def format(self, record):
        return json.dumps({"status": "error" if record.levelno >= logging.ERROR else "warning"})


@contextmanager
def listener(args):
    """Bind only a new private socket or a loopback port. Never replace existing files."""
    path = args.socket
    inode = None
    with socket.socket(socket.AF_UNIX if path else socket.AF_INET, socket.SOCK_STREAM) as sock:
        try:
            if path:
                private_directory(path.parent)
                previous = os.umask(0o077)
                try:
                    sock.bind(str(path))
                finally:
                    os.umask(previous)
                inode = path.lstat().st_ino
                path.chmod(0o600)
            else:
                sock.bind(("127.0.0.1", args.port))
            sock.listen()
            sock.setblocking(False)
            yield sock
        finally:
            if inode is not None:
                try:
                    if path.lstat().st_ino == inode:
                        path.unlink()
                except FileNotFoundError:
                    pass


async def run(args):
    url = validate_environment(os.environ)
    os.environ["ERP_RELEASE_PROFILE"] = "pilot"
    # No app settings, dotenv or engine import takes place before profile selection.
    from app.core.config import PILOT, settings
    from app.core.database import engine
    from app.main import app

    try:
        if (not PILOT or engine.url != url or engine.echo or app.debug
                or settings.jwt_secret != os.environ["JWT_SECRET"]):
            raise ReleaseError("profile_mismatch")
        head = migration_head()
        issue = await diagnose(engine, head)
        if issue:
            raise ReleaseError(issue)
        if args.check:
            emit(status="ready")
            return
        entry = Pilot(app, engine, head)
        if os.environ.get("ERP_DESKTOP_SPACE") == "office":
            from app.team_access import OfficeBoundary
            entry = OfficeBoundary(entry)
        config = uvicorn.Config(entry, log_config=None, access_log=False,
                                server_header=False, proxy_headers=False, ws="none", workers=1)
        with listener(args) as sock:
            if args.socket:
                emit(status="listening", transport="unix")
            else:
                emit(status="listening", transport="tcp", port=sock.getsockname()[1])
            await uvicorn.Server(config).serve(sockets=[sock])
    finally:
        await engine.dispose()


def main(argv=None):
    handler = logging.StreamHandler()
    handler.setFormatter(_SafeEvents())
    logging.basicConfig(level=logging.WARNING, handlers=[handler], force=True)
    logging.captureWarnings(True)
    # Uvicorn replays SIGTERM after shutdown. Unwind through the socket and
    # engine cleanup just as for Ctrl+C instead of exiting before finally.
    previous = signal.signal(signal.SIGTERM, signal.default_int_handler)
    try:
        asyncio.run(run(arguments(argv)))
    except KeyboardInterrupt:
        return 0
    except ReleaseError as exc:
        emit(status="unavailable", reason=exc.args[0])
        return 1
    except Exception:
        emit(status="unavailable", reason="startup_failed")
        return 1
    finally:
        signal.signal(signal.SIGTERM, previous)
    return 0


if __name__ == "__main__":
    sys.exit(main())

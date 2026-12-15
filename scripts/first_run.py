"""Local setup broker. Never mounted on the account or demo server."""
import argparse
import asyncio
import fcntl
import hmac
import json
import logging
import os
from pathlib import Path
import secrets
import select
import signal
import socket
import subprocess
import sys
import time
from urllib.parse import urlsplit
from urllib.request import build_opener, ProxyHandler

import uvicorn
from starlette.requests import Request
from starlette.responses import JSONResponse, Response

from app.release import private_directory
from scripts.release_setup import SetupError, _unique_pairs, provision, validate_profile

ROOT = Path(__file__).resolve().parents[1]
ASSETS = ROOT / "app" / "data"
PAGES = {"/": ("first_run.html", "text/html"), "/first_run.css": ("first_run.css", "text/css"),
         "/first_run.js": ("first_run.js", "text/javascript")}
HEADERS = {
    "Cache-Control": "no-store",
    "Content-Security-Policy": "default-src 'none'; script-src 'self'; style-src 'self'; "
                               "connect-src 'self'; img-src 'self'; base-uri 'none'; "
                               "form-action 'none'; frame-ancestors 'none'",
    "Referrer-Policy": "no-referrer", "X-Content-Type-Options": "nosniff", "X-Frame-Options": "DENY",
    "Cross-Origin-Opener-Policy": "same-origin", "Cross-Origin-Resource-Policy": "same-origin",
}
MAX_REQUEST = 8192
OFFLINE = "postgresql+asyncpg://offline@127.0.0.1:1/offline"


def unpack(data):
    """Allow only the four first-run inputs. Destination and permissions are never client inputs."""
    if not isinstance(data, dict) or set(data) != {"company", "owner", "password", "confirmation"}:
        raise SetupError("Перевірте склад даних.")
    company, owner = data["company"], data["owner"]
    if (not isinstance(company, dict) or not isinstance(owner, dict)
            or set(company) - {"name", "edrpou", "salary_payment_day", "vat_number"}
            or set(owner) != {"email", "first_name", "last_name"}):
        raise SetupError("Перевірте реквізити та дані адміністратора.")
    password = data["password"]
    if (not isinstance(password, str) or len(password.strip()) < 12 or len(password) > 256
            or not password.isprintable()):
        raise SetupError("Введіть від 12 до 256 символів без керівних знаків.")
    if password != data["confirmation"]:
        raise SetupError("Паролі не збігаються.")
    try:
        profile = validate_profile({"company": company, "owner": owner})
        if not profile.company.name or len(profile.owner.email) > 254:
            raise ValueError
    except (ValueError, TypeError):
        raise SetupError("Перевірте назву, коди, день виплати та робочу пошту.") from None
    return profile, password


def local_env(root):
    return dict(PATH="/opt/homebrew/bin:/usr/bin:/bin:/usr/sbin:/sbin", HOME=str(root),
                LC_ALL="C", USER=root.owner(), PYTHONNOUSERSITE="1", PYTHONDONTWRITEBYTECODE="1",
                ERP_RELEASE_PROFILE="pilot", JWT_SECRET=secrets.token_urlsafe(48), DATABASE_URL=OFFLINE)


class Workspace:
    """One local runtime with its own signing key and non-owner connection."""
    def __init__(self, database, label, directory):
        self.db = database
        self.label = label
        self.directory = directory
        self.started = False
        self.server = None
        self.backups = None

    def prepare(self):
        if not self.started:
            try:
                self.db.prepare()
            except Exception:
                self.db.stop()
                raise
            self.started = True

    def configured(self):
        if not self.started and not os.path.lexists(self.directory / "cluster"):
            return False
        self.prepare()
        return self.db.configured()

    def launch(self):
        self.prepare()
        if not self.db.configured():
            raise RuntimeError("empty")
        if self.server and self.server.poll() is None:
            return self.url
        env = local_env(self.directory)
        env.update(DATABASE_URL=self.db.url(), ERP_DESKTOP_SPACE=self.label)
        if self.label == "office":
            from scripts.office_schedule import OfficeSchedule
            if self.backups is None:
                self.backups = OfficeSchedule(self.db)
            env.update(self.backups.start())
        args = [sys.executable, "-B", "-s", "-m", "scripts.release_server", "--port", "0"]
        self.server = subprocess.Popen(args, cwd=ROOT, env=env, stdin=subprocess.DEVNULL,
                                       stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
        try:
            if not select.select([self.server.stdout], [], [], 40)[0]:
                raise RuntimeError("timeout")
            status = json.loads(self.server.stdout.readline())
            if status["status"] != "listening" or status["transport"] != "tcp":
                raise RuntimeError("server unavailable")
            base = f"http://127.0.0.1:{int(status['port'])}"
            client = build_opener(ProxyHandler({}))
            with client.open(base + "/ready", timeout=10) as response:
                if json.load(response) != {"status": "ready"} or self.server.poll() is not None:
                    raise RuntimeError("not ready")
            self.url = base + "/app"
            return self.url
        except Exception:
            self.close_server()
            raise

    def close_server(self):
        if self.server:
            if self.server.poll() is None:
                self.server.terminate()
                self.server.wait(timeout=30)
            self.server.stdout.close()
            self.server = None

    def stop(self):
        self.close_server()
        if self.backups is not None:
            self.backups.close()
            self.backups = None
        if self.started:
            self.db.stop()
            self.started = False


def json_reply(data, status=200):
    return JSONResponse(data, status, headers=HEADERS)


def error(message, status):
    return json_reply({"error": message}, status)


class Wizard:
    def __init__(self, office, demo, port):
        self.office, self.demo = office, demo
        self.origin = f"http://127.0.0.1:{port}"
        self.token = ""
        self.until = 0
        self.lock = asyncio.Lock()

    def ticket(self):
        # Delivered through the local app's anonymous pipe, never a request path or process argument.
        self.token = secrets.token_urlsafe(32)
        self.until = time.monotonic() + 1800
        return self.origin + "/#" + self.token

    def allowed(self, request):
        tokens = request.headers.getlist("x-erp-setup")
        return (len(tokens) == 1 and tokens[0].isascii() and time.monotonic() < self.until
                and hmac.compare_digest(self.token, tokens[0]))

    async def dispatch(self, request):
        path, method, headers = request.url.path, request.method, request.headers
        refused = error("Відкрийте ERP ще раз через іконку програми.", 403)
        if (headers.getlist("host") != [urlsplit(self.origin).netloc] or request.scope["query_string"]
                or headers.getlist("origin") not in ([], [self.origin])):
            return refused
        if path in PAGES and method == "GET":
            filename, kind = PAGES[path]
            return Response((ASSETS / filename).read_bytes(), media_type=kind, headers=HEADERS)
        if not self.allowed(request):
            return refused
        if path == "/status" and method == "GET":
            async with self.lock:
                return json_reply(dict(configured=await asyncio.to_thread(self.office.configured),
                                       demo=self.demo is not None))
        if (method != "POST" or path not in ("/setup", "/open", "/demo")
                or headers.getlist("origin") != [self.origin] or len(headers.getlist("content-type")) != 1
                or headers["content-type"].split(";")[0].strip().lower() != "application/json"):
            return refused
        if "transfer-encoding" in headers or not headers.get("content-length", "").isdigit():
            return error("Перевірте формат запиту.", 400)
        if int(headers["content-length"]) > MAX_REQUEST:
            return error("Забагато даних.", 413)
        try:
            body = await asyncio.wait_for(request.body(), 5)
            if len(body) > MAX_REQUEST:
                return error("Забагато даних.", 413)
            data = json.loads(body.decode("utf-8"), object_pairs_hook=_unique_pairs)
        except (ValueError, RecursionError, TimeoutError):
            return error("Перевірте формат запиту.", 400)
        async with self.lock:
            if not self.allowed(request):
                return refused
            if path != "/setup" and data != {}:
                return error("Зайві дані в запиті.", 400)
            if path == "/demo":
                if self.demo is None:
                    return error("Демоверсію не встановлено.", 404)
                return json_reply({"url": await asyncio.to_thread(self.demo.launch)})
            configured = await asyncio.to_thread(self.office.configured)
            if path == "/setup":
                if configured:
                    return error("Підприємство вже створено. Перейдіть до входу.", 409)
                try:
                    profile, password = unpack(data)
                except SetupError as exc:
                    return error(str(exc), 422)
                await asyncio.to_thread(self.office.prepare)
                db = self.office.db
                await provision(profile, password, db.url(owner=True), db.database, office=True)
            elif not configured:
                return error("Спочатку створіть підприємство.", 409)
            return json_reply({"url": await asyncio.to_thread(self.office.launch)})

    async def __call__(self, scope, receive, send):
        try:
            response = await self.dispatch(Request(scope, receive))
        except Exception:
            # Never include payload, credentials, connection strings or server exceptions.
            response = error("Не вдалося відкрити базу. Повторно відкрийте ERP та перевірте стан підприємства.", 503)
        await response(scope, receive, send)


async def serve(directory, pg_bin, desktop):
    from scripts.first_db import LocalDB
    office_dir = directory / "Office"
    office_dir.mkdir(mode=0o700, exist_ok=True)
    private_directory(office_dir)
    office = Workspace(LocalDB(office_dir, pg_bin), "office", office_dir)
    demo = None
    demo_dir = directory / "Demo"
    if desktop and demo_dir.exists():
        from scripts.first_demo import DemoDB
        private_directory(demo_dir)
        demo = Workspace(DemoDB(demo_dir, pg_bin), "demo", demo_dir)
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        sock.listen()
        sock.setblocking(False)
        app = Wizard(office, demo, sock.getsockname()[1])
        cfg = uvicorn.Config(app, lifespan="off", access_log=False, log_config=None, server_header=False,
                             ws="none", proxy_headers=False, timeout_keep_alive=4, limit_concurrency=20)
        server = uvicorn.Server(cfg)
        # Native launcher owns the anonymous pipe. Closing it terminates the broker.
        def command():
            line = sys.stdin.readline()
            if line == "open\n":
                print(app.ticket(), flush=True)
            else:
                server.should_exit = True
                asyncio.get_running_loop().remove_reader(sys.stdin)
        if desktop:
            asyncio.get_running_loop().add_reader(sys.stdin, command)
        try:
            print(app.ticket(), flush=True)
            await server.serve(sockets=[sock])
        finally:
            if desktop:
                asyncio.get_running_loop().remove_reader(sys.stdin)
            try:
                office.stop()
            finally:
                if demo:
                    demo.stop()


def main():
    parser = argparse.ArgumentParser(allow_abbrev=False)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--desktop", action="store_true")
    mode.add_argument("--test-dir", type=Path)
    parser.add_argument("--no-browser", action="store_true")
    parser.add_argument("--pg-bin", required=True, type=Path)
    args = parser.parse_args()
    os.umask(0o077)
    if args.desktop:
        if args.no_browser or sys.stdout.isatty() or sys.stdin.isatty():
            raise ValueError("use the desktop launcher")
        directory = Path.home() / "Library/Application Support/ERP UA"
        directory.mkdir(mode=0o700, exist_ok=True)
    else:
        directory = args.test_dir.resolve()
        if not args.no_browser or directory.parent != Path("/private/tmp") or not directory.name.startswith("wiz"):
            raise ValueError("private test directory required")
    private_directory(directory)
    with (directory / "first.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        os.environ.clear()
        os.environ.update(local_env(directory))
        logging.disable(logging.CRITICAL)
        signal.signal(signal.SIGTERM, signal.default_int_handler)
        try:
            asyncio.run(serve(directory, args.pg_bin, args.desktop))
        except KeyboardInterrupt:
            pass


if __name__ == "__main__":
    main()

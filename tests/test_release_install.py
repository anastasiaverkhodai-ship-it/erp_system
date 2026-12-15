"""Works with stdlib unittest and the pilot packages alone. No pytest, DB or network needed."""
from importlib.metadata import version
from io import BytesIO
import os
from pathlib import Path
import re
import secrets
import subprocess
import sys
import unittest
from zipfile import ZipFile


ROOT = Path(__file__).resolve().parents[1]


def _probe():
    import jwt
    from app.core.database import engine
    from app.core.security import create_access_token, hash_password, verify_password
    from app.main import app
    from app.services.payroll_d5_full_source_extraction import _pdf
    from app.services.reports_common import metric, report, row
    from app.services.reports_export import render
    from scripts.release_server import migration_head

    assert not app.debug and not engine.echo and engine.dialect.driver == "asyncpg"
    assert migration_head()
    password = secrets.token_urlsafe()
    stored = hash_password(password)
    assert stored.startswith("$argon2") and verify_password(password, stored)
    token = create_access_token(7)
    assert jwt.decode(token, os.environ["JWT_SECRET"], algorithms=["HS256"])["sub"] == "7"
    data = report([("name", "Запис", "text"), ("value", "Сума", "money")],
                  [row({"name": "Кошти", "value": "25.03"}, {})], [metric("Сума", "25.03")])
    data.update(title="Контрольний звіт", start="2026-01-01", end="2026-01-31",
                company_name="Перевірка", filters=[], hash="0" * 64)
    with ZipFile(BytesIO(render(data, "xlsx"))) as book:
        assert "xl/worksheets/sheet1.xml" in book.namelist()
    assert "Кошти" in _pdf(render(data, "pdf"))[0]["text"]


class PilotInstall(unittest.TestCase):
    def test_pinned_runtime(self):
        names = set()
        for line in (ROOT / "requirements-release.txt").read_text().splitlines():
            if not line or line.startswith("#"):
                continue
            name, expected = line.split("==")
            name = re.sub(r"\[.*\]$", "", name)
            with self.subTest(package=name):
                self.assertNotIn(name.casefold(), names)
                self.assertEqual(version(name), expected)
            names.add(name.casefold())
        self.assertTrue({"fastapi", "asyncpg", "pyjwt", "pwdlib", "python-multipart"} <= names)

    def test_clean_server_import_auth_and_reports(self):
        # Keep production environment variables and the developer's dotenv out of the child process.
        env = dict(PATH=os.environ["PATH"], ERP_RELEASE_PROFILE="pilot", JWT_SECRET=secrets.token_urlsafe(48),
                   DATABASE_URL="postgresql+asyncpg://offline@127.0.0.1:1/offline")
        subprocess.run([sys.executable, "-B", "-c",
                        "import runpy; runpy.run_path('tests/test_release_install.py')['_probe']()"],
                       env=env, cwd=ROOT, timeout=60, check=True)

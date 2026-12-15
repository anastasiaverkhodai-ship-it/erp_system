"""First-run validation must never connect, grant access, or echo supplied data."""
import json
from pathlib import Path
import subprocess
import sys
import os

import pytest

from scripts import release_setup as setup

ROOT = Path(__file__).resolve().parents[1]
EXAMPLE = ROOT / "docs/release_setup.example.json"


def test_cli_validates_offline_even_without_application_settings():
    result = subprocess.run(
        [sys.executable, "-B", "-m", "scripts.release_setup", "--dry-run", "docs/release_setup.example.json"],
        env={"PATH": os.environ["PATH"], "LC_ALL": "C", "ERP_SETUP_DATABASE_URL": "not-a-url"},
        cwd=ROOT, capture_output=True, text=True, timeout=30)
    assert result.returncode == 0 and "Звернень до бази не було" in result.stdout
    assert "owner@example.com" not in result.stdout + result.stderr


@pytest.mark.parametrize("bad", [
    "secret", "role", "company_id", "duplicate_key", "duplicate_sku", "malformed_code",
    "wrong_unit", "other_format", "missing_name", "duplicate_party",
])
def test_bad_files_do_not_leak_input_or_open_database(tmp_path, monkeypatch, capsys, bad):
    monkeypatch.setenv("DATABASE_URL", "postgresql+asyncpg://offline@127.0.0.1:1/offline")
    monkeypatch.setenv("JWT_SECRET", "offline-validation-only")
    monkeypatch.setattr(setup, "create_async_engine", lambda *a, **k: pytest.fail("database attempted"))
    data = json.loads(EXAMPLE.read_text())
    if bad == "secret":
        data["owner"]["password"] = "PRIVATE-VALUE"
    elif bad == "role":
        data["owner"]["role"] = "admin"
    elif bad == "company_id":
        data["products"][0]["company_id"] = 15
    elif bad == "duplicate_sku":
        data["products"].append(dict(data["products"][0], sku=" t-01 "))
    elif bad == "malformed_code":
        data["company"]["edrpou"] = "1234567X"
    elif bad == "wrong_unit":
        data["products"][0]["base_uom_code"] = "unknown"
    elif bad == "other_format":
        data["counterparties"][0]["kind"] = "trade"
    elif bad == "missing_name":
        data["owner"]["first_name"] = "  "
    elif bad == "duplicate_party":
        data["counterparties"].append(data["counterparties"][0])
    path = tmp_path / "input.json"
    raw = json.dumps(data)
    if bad == "duplicate_key":
        raw = '{"owner":"PRIVATE-VALUE",' + raw[1:]
    path.write_text(raw)
    assert setup.main([str(path)]) == 1
    out, err = capsys.readouterr()
    assert err and not out and "PRIVATE-VALUE" not in err and "owner@example.com" not in err


@pytest.mark.parametrize("url", [
    "", "postgresql+asyncpg://owner@remote/new", "postgresql+asyncpg://owner@/other?host=/tmp",
    "postgresql+asyncpg://erp_user@/new?host=/tmp", "postgresql+asyncpg://owner@/new?host=/tmp&host=remote",
    "postgresql+asyncpg://owner@/new?host=/tmp&service=default",
    "postgresql+asyncpg://owner@/new?host=/tmp,remote", "postgresql+asyncpg://owner@/new?host=/tmp&port=0",
])
def test_url_must_target_an_explicit_local_owner_and_named_database(url):
    with pytest.raises(setup.SetupError):
        setup.destination(url, "new")


def test_minimal_company_does_not_create_sample_records(tmp_path, monkeypatch):
    monkeypatch.setenv("DATABASE_URL", "postgresql+asyncpg://offline@127.0.0.1:1/offline")
    monkeypatch.setenv("JWT_SECRET", "offline-validation-only")
    src = json.loads(EXAMPLE.read_text())
    path = tmp_path / "input.json"
    path.write_text(json.dumps({k: src[k] for k in ("owner", "company")}))
    p = setup.load_profile(path)
    assert not p.warehouses and not p.products and not p.counterparties

"""Isolated API rehearsal. Run as a module from the release checkout, never on a shared DB."""
import asyncio
from datetime import date, timedelta
import os
from pathlib import Path
import secrets
import shutil
import subprocess
import sys
import tempfile
from unittest.mock import AsyncMock, patch

import httpx
from fastapi import HTTPException
from scripts.first_db import LocalDB


async def rehearsal(d):
    from scripts.release_setup import provision, validate_profile
    from app.main import app
    from app.api.v1.management import Access
    from app.services import opening_wizard as wizard
    from app.core.database import engine
    account = dict(email="check@example.com", first_name="Тест", last_name="Приклад")
    pw = secrets.token_urlsafe(27)
    profile = validate_profile(dict(owner=account, company=dict(name="Перевірка", edrpou="00000001")))
    await provision(profile, pw, d.url(owner=True), d.database, office=True)
    async with httpx.AsyncClient(base_url="http://127.0.0.1/api/v1/", transport=httpx.ASGITransport(app=app)) as client:
        response = await client.post("auth/login", json=dict(email=account["email"], password=pw))
        assert response.status_code == 200
        client.headers["Authorization"] = "Bearer " + response.json()["access_token"]
        base = "companies/1/"

        async def send(path, data=None, expected=(200,201)):
            result = await client.request("GET" if data is None else "POST", base + path, json=data)
            assert result.status_code in expected, result.text[:330]
            return result.json()

        def db_state():
            return d._sql("""SELECT (SELECT count(*) FROM accounting_periods),
                (SELECT count(*) FROM opening_balances), (SELECT count(*) FROM journal_entries),
                (SELECT count(*) FROM documents), (SELECT count(*) FROM stock_ledger),
                (SELECT count(*) FROM counterparty_open_items), (SELECT count(*) FROM fixed_asset_opening_balances),
                (SELECT count(*) FROM stock_lots), (SELECT count(*) FROM stock_balances),
                (SELECT count(*) FROM fixed_assets WHERE status='in_service')""", d.database)

        assert (await client.get("companies/2/opening-wizard")).status_code == 403
        first = await send("opening-wizard")
        ids = {x["code"]: x["id"] for x in first["accounts"]}
        assert first["can_post"] and first["can_open_period"] and not first["history"]
        assert not first["blocked_reason"] and not first["periods"]
        await send("warehouses", dict(name="Тест"))
        await send("products", dict(name="Товар", sku="Т-01", base_uom_code="pcs"))
        await send("counterparties", dict(name="Тест", edrpou="00000002", counterparty_type="both"))
        await send("contracts", dict(counterparty_id=1, number="Д-1", contract_type="purchase", start_date="2025-01-01"))
        await send("fixed-assets/groups", dict(name="Обладнання", code="01"))
        await send("fixed-assets", dict(asset_number="01", name="Приклад", acquisition_date="2025-01-01",
             original_cost="100.00", useful_life_months=60, depreciation_method="straight_line",
             asset_account_id=ids["10"], accumulated_depreciation_account_id=ids["13"],
             depreciation_expense_account_id=ids["92"], asset_group_id=1))
        setup = await send("opening-wizard")
        assert len(setup["fixed_assets"]) == 1

        def line(code, debit="0", credit="0"):
            return dict(account_id=ids[code], debit=debit, credit=credit)

        def debt(kind, amount):
            return dict(counterparty_id=1, reference=kind, item_type=kind, document_date="2025-12-01",
                        due_date="2026-01-02", amount=amount, contract_id=1 if kind=="payable" else None)

        data = dict(description="ОСВ за грудень", opening_date="2025-12-31", source_debit="250.01",
                    source_credit="250.01", open_period=True, lines=[
                        line("311","100"), line("361","30"), line("281","20.01"), line("10","100"),
                        line("13",credit="50"), line("631",credit="40"), line("40",credit="160.01")],
                    stock=[dict(product_id=1,warehouse_id=1,quantity="2.0000",unit_cost="10.0025")],
                    debts=[debt("receivable","30"),debt("payable","40")],
                    fixed_assets=[dict(fixed_asset_id=1, acquisition_date="2025-01-01", in_service_date="2025-01-02",
                                       original_cost="100", accumulated_depreciation="50")])
        preview = "opening-wizard/preview"
        post = "opening-wizard/post"
        for invalid in (
            dict(source_credit="250.02"), dict(open_period=False),
            dict(opening_date=(date.today() + timedelta(days=1)).isoformat()),
            dict(lines=[*data["lines"][:-1], line("40", credit="160")]),
            dict(lines=[line("311", "250.01"), line("311", credit="250.01")], stock=[], debts=[], fixed_assets=[]),
            dict(lines=[line("311", "250.01"), line("311", credit="1"), line("40", credit="249.01")],
                 stock=[], debts=[], fixed_assets=[]),
            dict(lines=[line("311", "250"), line("311", "0.01"), line("40", credit="250.01")],
                 stock=[], debts=[], fixed_assets=[]),
            dict(lines=[dict(data["lines"][0], account_id=2147483647), *data["lines"][1:]]),
            dict(stock=[]), dict(stock=data["stock"] * 2),
            dict(stock=[dict(data["stock"][0], warehouse_id=2147483647)]),
            dict(debts=[]), dict(debts=data["debts"] * 2),
            dict(debts=[dict(data["debts"][0], contract_id=1), data["debts"][1]]),
            dict(debts=[data["debts"][0], dict(data["debts"][1], document_date="2026-01-01")]),
            dict(fixed_assets=[]), dict(fixed_assets=data["fixed_assets"] * 2),
            dict(fixed_assets=[dict(data["fixed_assets"][0], in_service_date="2026-01-01")]),
        ):
            error = await send(preview, dict(data, **invalid))
            assert error["errors"] and not error["token"], invalid
        for invalid in (
            dict(description="  "), dict(source_credit=250.01), dict(source_credit="2.5001e2"),
            dict(source_credit="250.010"), dict(open_period=1), dict(extra=True),
            dict(stock=[dict(data["stock"][0], warehouse_id=True)]),
            dict(debts=[dict(data["debts"][0], due_date="2025-11-30")]),
            dict(fixed_assets=[dict(data["fixed_assets"][0], accumulated_depreciation="100.01")]),
        ):
            await send(preview, dict(data, **invalid), (422,))
        reply = await send(preview, data)
        conflict = dict(data, description="Інша ОСВ")
        other_preview = await send(preview, conflict)
        assert not reply["errors"] and reply["stock"]=="20.01" and reply["token"], reply
        assert not (await send("opening-wizard"))["periods"]
        confirmation = dict(data, confirm=True, token=reply["token"])
        for missing in wizard.POST:
            restricted = Access(company=None, actor_id=1, rights=set(wizard.READ | wizard.POST) - {missing})
            try:
                await wizard.submit(None, restricted, wizard.Confirmation.model_validate(confirmation))
            except PermissionError:
                pass
            else:
                raise AssertionError(f"Accepted without {missing}")
        for changed in (dict(confirm=False), dict(token="a"*64), dict(description="Інша ОСВ"), dict(open_period=False)):
            await send(post, dict(confirmation, **changed), (409,))
        empty = "0|0|0|0|0|0|0|0|0|0"
        assert db_state() == empty
        with patch("app.services.desktop_backup.before_opening", new=AsyncMock(side_effect=HTTPException(503))):
            rejected = await send(post, confirmation)
            assert rejected["errors"] and not rejected["posted_id"]
        assert db_state() == empty
        with patch("app.services.opening_wizard.history", new=AsyncMock(return_value={"matched": False})):
            await send(post, confirmation, (409,))
        assert db_state() == empty
        # Two tabs submit the same preview. There must be a single write and a single backup pair.
        with patch("app.services.desktop_backup.before_opening", new=AsyncMock()) as before, \
                patch("app.services.desktop_backup.after_opening", new=AsyncMock()) as after:
            response, retry = await asyncio.gather(send(post, confirmation), send(post, confirmation))
            before.assert_awaited_once()
            after.assert_awaited_once()
        assert response["posted_id"] and not response["errors"], response
        assert retry["posted_id"] == response["posted_id"]
        assert db_state() == "1|1|1|1|1|2|1|1|1|1"
        assert d._sql("SELECT count(*),sum(debit),sum(credit) FROM journal_entry_lines", d.database) == "7|250.01|250.01"
        assert (await send(preview, data))["errors"]
        await engine.dispose()
        d.stop()
        d.prepare()
        saved = await send("opening-wizard")
        assert len(saved["history"]) == 1 and len(saved["periods"]) == 1
        assert saved["history"][0]["matched"] and saved["history"][0]["debit"] == "250.01"
        assert saved["history"][0]["stock"] == data["stock"]
        assert saved["history"][0]["source_credit"] == data["source_credit"]
        assert len(saved["history"][0]["debts"]) == 2 and len(saved["history"][0]["fixed_assets"]) == 1
        assert saved["blocked_reason"]
        # A stale preview for another source cannot replace an already posted opening.
        rejected = await send(post, dict(conflict, token=other_preview["token"], confirm=True))
        assert rejected["errors"] and not rejected["posted_id"]
        # Replay of an identical posting stays safe after a full database restart.
        assert (await send(post, confirmation))["posted_id"] == response["posted_id"]
        assert db_state() == "1|1|1|1|1|2|1|1|1|1"
        print("Opening API PASS", flush=True)
    await engine.dispose()


def main():
    os.umask(0o077)
    root = Path(tempfile.mkdtemp(prefix="open", dir="/private/tmp" if sys.platform == "darwin" else "/tmp"))
    office = root / "Office"
    office.mkdir(mode=0o700)
    db = LocalDB(office, Path(shutil.which("pg_ctl")).parent)
    try:
        db.prepare()
        os.environ.clear()
        os.environ.update(ERP_RELEASE_PROFILE="pilot", DATABASE_URL=db.url(), JWT_SECRET=secrets.token_urlsafe(48),
                          HOME=str(root), PATH="/opt/homebrew/bin:/bin:/usr/bin")
        asyncio.run(rehearsal(db))
    finally:
        db.stop()
        if not (office / "cluster/pg/postmaster.pid").exists():
            shutil.rmtree(root)


def test_isolated_opening():
    root = Path(__file__).resolve().parents[1]
    subprocess.run([sys.executable, "-B", __file__], check=True, cwd=root,
                   env={"PATH": os.environ["PATH"], "PYTHONPATH": str(root)}, timeout=360)


if __name__ == "__main__":
    main()

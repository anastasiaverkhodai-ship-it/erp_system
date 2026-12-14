"""Workspace contracts and exact presentation. No database or external server."""
import re
import subprocess
from pathlib import Path

import pytest
from httpx import ASGITransport, AsyncClient

from app.api.v1.desk import ASSETS
from app.main import app
from scripts.seed_rbac import PERMISSIONS

ROOT = Path(__file__).resolve().parents[1]
DATA = ROOT / "app" / "data"


@pytest.mark.asyncio
async def test_frontend_is_self_contained():
    async with AsyncClient(transport=ASGITransport(app=app),base_url="https://example.test") as client:
        for path in ["/app"] + ["/app/assets/"+asset for asset in sorted(ASSETS)]:
            response = await client.get(path)
            assert response.status_code == 200 and response.headers["cache-control"]=="no-store"
            assert response.headers["x-content-type-options"]=="nosniff"
            assert response.headers["referrer-policy"]=="no-referrer"
            policy = response.headers["content-security-policy"]
            assert "frame-ancestors 'none'" in policy and "connect-src 'self'" in policy
            assert "unsafe-inline" not in policy and "unsafe-eval" not in policy
            assert response.content == (DATA/("desk.html" if path=="/app" else path.split("/")[-1])).read_bytes()
            if path=="/app":
                assert '<html lang="uk">' in response.text and 'autocomplete="current-password"' in response.text
                assert 'type="module"' in response.text and "/docs" not in response.text
            if path.endswith(".js"):
                for key in ("localStorage","sessionStorage","innerHTML","outerHTML","insertAdjacentHTML",
                            "document.write","eval(","new Function","document.cookie"):
                    assert key not in response.text
                for asset in re.findall(r'from "\./([^"]+)"',response.text):
                    assert asset in ASSETS
        assert (await client.get("/health")).json()=={"status":"ok"}
        assert (await client.get("/")).json()=={"message":"ERP API is running"}


@pytest.mark.asyncio
@pytest.mark.parametrize("filename",["exchange.js","desk.html","../desk.py","desk_config.js","%2e%2e%2fdesk.py"])
async def test_no_other_files_exposed(filename):
    async with AsyncClient(transport=ASGITransport(app=app),base_url="https://example.test") as client:
        assert (await client.get("/app/assets/"+filename)).status_code==404


def test_permission_names_do_not_change_grants():
    from scripts.seed_role_permissions import ROLE_PERMISSIONS
    for permission in ("cash_desks.manage","bank_accounts.manage"):
        assert PERMISSIONS.count(permission)==1
        assert not any(permission in grants for grants in ROLE_PERMISSIONS.values())


def run_js(command):
    subprocess.run(["node","--input-type=module","-e",r'''
        import assert from "node:assert/strict";
        import {summarize} from "./desk_home.js";
        import {modules} from "./desk_views.js";
        import {dateText,amount} from "./desk_ui.js";
        const ctx=permissions=>({permissions,assignable:[],roles:[],company:{name:"Синтетичне"}});
        const payment={direction:"incoming",payment_date:"2024-02-29",currency_code:"UAH",
                       status:"confirmed",amount:"9999999999999999.99"};
    '''+command],check=True,cwd=DATA,timeout=12)


def test_confirmed_uah_only():
    run_js('''
        const rows=[payment,{...payment,amount:"0.02",direction:"outgoing"},
          {...payment,payment_date:"2024-03-01"},{...payment,currency_code:"USD"},
          {...payment,status:"draft"},{...payment,status:"cancelled"}];
        const s=summarize(rows,"2024-02");
        assert.equal(s.incoming-s.outgoing,999999999999999997n);
        assert.equal(s.rows.length,4);
        assert.equal(s.groups[5].label,"26–29");
        assert.equal(s.groups[5].incoming,s.incoming);
        assert.equal(s.groups[0].outgoing,0n);
        assert.equal(summarize(rows,"2023-02").groups[5].label,"26–28");
        assert.equal(summarize([],"2024-01").outgoing,0n);
    ''')


def test_precision_and_localization():
    run_js(r'''
        assert.equal(amount(payment.amount).replace(/\s/g,""),"9999999999999999,99");
        assert.equal(dateText("2026-04-04"),"04.04.2026");
        assert.equal(dateText("2026-11-30T23:59:00Z",true),"01.12.2026, 01:59");
        assert.equal(dateText(null),"—");
        for(const amount of [5,"4.051","1e4","",null]) {
          assert.throws(()=>summarize([{...payment,amount}],"2024-02"));
        }
    ''')


def test_navigation_is_per_company():
    run_js('''
        assert.deepEqual(modules(ctx([])).map(m=>m.key),["admin"]);
        const personal=modules(ctx(["counterparties.read","users.read"]));
        assert.deepEqual(personal.map(m=>m.key),["catalog","admin"]);
        assert.deepEqual(personal[0].views.map(v=>v.key),["counterparties"]);
        assert(!modules(ctx(["reports.read"])).some(m=>m.key==="services"));
        const all=modules(ctx(["reports.read","journal_entries.read","employees.read","payments.read"]));
        for(const key of ["reports","services","payroll","cash","bank"]) assert(all.some(m=>m.key===key));
        assert(!all.some(m=>m.key==="sales"));
        assert(!modules(ctx([]))[0].views.some(v=>v.key==="users"));
    ''')

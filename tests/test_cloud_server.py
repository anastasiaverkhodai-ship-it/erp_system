"""Real PostgreSQL and HTTP under an isolated trusted-edge fixture."""
import base64
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
import os
from pathlib import Path
import secrets
import select
import shutil
import subprocess
import sys
import tempfile
import time

import httpx
import pytest

from app.cloud_auth import totp


HOST = "test.up.railway.app"
HEADERS = {"Host": HOST, "Origin": "https://" + HOST, "X-Forwarded-Proto": "https", "X-Real-IP": "203.0.113.1"}


@contextmanager
def volume():
    root = Path(tempfile.mkdtemp(prefix="erpcloud", dir="/private/tmp" if sys.platform=="darwin" else "/tmp"))
    try:
        yield root, secrets.token_hex(32)
    finally:
        if not any(root.rglob("postmaster.pid")):
            shutil.rmtree(root)


@contextmanager
def hosted(existing=None):
    if existing is None:
        with volume() as store, hosted(store) as fixture:
            yield fixture
        return
    root, key = existing
    setup = secrets.token_urlsafe(36)
    env = dict(PATH=os.environ["PATH"], HOME=str(root), RAILWAY_PUBLIC_DOMAIN=HOST,
               ERP_SETUP_KEY=setup, ERP_OTP_KEY=key)
    cmd = [sys.executable, "-B", "-s", "-m", "scripts.cloud_server", "--pg-bin",
           str(Path(shutil.which("pg_ctl")).parent), "--test-dir", str(root)]
    proc = subprocess.Popen(cmd, cwd=Path(__file__).resolve().parents[1], env=env, stdout=subprocess.PIPE,
                            stderr=subprocess.PIPE, text=True)
    try:
        assert select.select([proc.stdout], [], [], 95)[0], "ERP startup timeout"
        import json
        line = proc.stdout.readline()
        assert line, "Hosted ERP startup failed"
        port = json.loads(line)["port"]
        with httpx.Client(base_url=f"http://127.0.0.1:{port}/api/v1/", headers=HEADERS,
                          trust_env=False, timeout=100) as api:
            assert api.get("cloud/state").status_code == 200
            yield api, setup
    finally:
        if proc.poll() is None:
            proc.terminate()
        proc.wait(timeout=55)
        log = proc.stderr.read()
        assert setup not in log and key not in log
        assert proc.returncode in (0,-15), log[-150:]
        assert not list(root.rglob("postmaster.pid"))


def owner(setup, secret):
    pw = secrets.token_urlsafe(21)
    return dict(company=dict(name="Тестовий облік",edrpou="00000001",salary_payment_day=5),
                owner=dict(first_name="Тест",last_name="Тестова",email="owner@example.com"),
                password=pw,confirmation=pw,setup_key=setup,
                otp_secret=base64.b32encode(secret).decode(),otp=totp(secret,int(time.time())//30-1))


def test_hosted():
    with volume() as store:
        with hosted(store) as (api, setup):
            assert not api.get("cloud/state").json()["configured"]
            for headers in ({"Host":"wrong.test"},{"X-Forwarded-Proto":"http"},
                            {"Origin":"https://other.invalid"},{"X-Forwarded-Host":"other.invalid"}):
                assert api.get("cloud/state",headers=headers).status_code==403
            assert api.post("auth/token",json={}).status_code==404
            assert api.post("auth/register",json={}).status_code==404
            secret=secrets.token_bytes(20)
            data=owner(setup,secret)
            for bad in (dict(setup_key="bad"),dict(otp="invalid"),dict(otp_secret="bad")):
                failed=api.post("cloud/setup",json=dict(data,**bad))
                assert failed.status_code==400 and data["password"] not in failed.text
                assert not api.get("cloud/state").json()["configured"]
            with ThreadPoolExecutor(2) as pool:
                codes=list(pool.map(lambda _:api.post("cloud/setup",json=data).status_code,range(2)))
            assert sorted(codes)==[200,409], codes
            auth=dict(email=data["owner"]["email"],password=data["password"])
            assert api.post("auth/login",json=auth).status_code==401
            assert api.post("auth/login",json=dict(auth,otp=data["otp"])).status_code==401
            payload=dict(auth,otp=totp(secret,int(time.time())//30))
            with ThreadPoolExecutor(2) as pool:
                replies=list(pool.map(lambda _:api.post("auth/login",json=payload),range(2)))
            assert sorted(r.status_code for r in replies)==[200,401]
            token=next(r.json()["access_token"] for r in replies if r.status_code==200)
            api.headers["Authorization"]="Bearer "+token
            assert api.get("companies/1/office-copies").json()["count"]==1
            assert api.get("companies/1/desk").json()["team_admin"]
            new=dict(email="staff@example.com",first_name="Тест",last_name="Приклад",role="manager")
            code=api.post("companies/1/team/invite",json=new).json()["code"]
            employee=secrets.token_bytes(20)
            pw=secrets.token_urlsafe(18)
            activation=dict(email=new["email"],code=code,password=pw,confirmation=pw,
                            otp_secret=base64.b32encode(employee).decode())
            assert api.post("team/activate",json=dict(activation,otp="wrong")).status_code==400
            assert api.get("companies/1/team").json()["members"][0]["status"]=="pending"
            enrolled=dict(activation,otp=totp(employee,int(time.time())//30-1))
            assert api.post("team/activate",json=enrolled).status_code==200
            assert api.post("team/activate",json=enrolled).status_code==400
            assert api.post("companies/1/office-copies",json={}).json()["count"]==2
        with hosted(store) as (api, _):
            assert api.get("cloud/state").json()["configured"]
            assert api.post("cloud/setup",json=data).status_code==409
            assert api.get("auth/me",headers={"Authorization":"Bearer "+token}).status_code==401
            assert api.post("auth/login",json=payload).status_code==401
            employee_login=dict(email=new["email"],password=pw,otp=totp(employee,int(time.time())//30))
            signed=api.post("auth/login",json=employee_login)
            assert signed.status_code==200
            api.headers["Authorization"]="Bearer "+signed.json()["access_token"]
            assert api.get("companies/1/team").status_code==403
            assert api.get("companies/1/office-copies").status_code==403
            assert api.get("companies/1/products").status_code==200

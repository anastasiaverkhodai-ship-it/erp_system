"""Bounds and cross-module contracts for exchange."""
from pathlib import Path

import pytest
from pydantic import ValidationError

from app.schemas.exchange import FileRequest, Send, Verification
from app.services.exchange import ADMIN, EXPORT, READ, WRITE
from app.services.exchange_documents import MAX_SIZE, decode, tax_package
from app.services.management_analysis import ManagementError


def test_grants_and_exports_are_explicit():
    seed = (Path(__file__).resolve().parents[1]/"scripts/seed_rbac.py").read_text()
    assert set(READ) == set(WRITE) == set(EXPORT) | {"receipt","tax"}
    assert all(set(WRITE[k]) >= set(READ[k]) for k in WRITE)
    assert all(f'"{p}"' in seed for p in set().union(*WRITE.values(),{ADMIN,"reports.read","journal_entries.read"}))


@pytest.mark.parametrize("extra", [
    {"content":None}, {"target_id":True}, {"target_id":0}, {"flow":"export"},
    {"kind":"bank_statement"}, {"kind":"receipt"}, {"company_id":1}, {"actor_id":1},
    {"request_key":"short"}, {"url":"https://example.test"}, {"kind":"other"},
    {"content":"x"*873817}, {"filename":"example.json"}, {"official":True},
])
def test_file_request_shape(extra):
    values = dict(flow="import",kind="trade",content="e30=",request_key="example_01")
    with pytest.raises(ValidationError):
        FileRequest(**dict(values,**extra))


@pytest.mark.parametrize("value",["", "====", "e31=", "a", "AAA= ", "aGk", "A"*873816])
def test_base64_canonical_and_size_limit(value):
    with pytest.raises(ManagementError):
        decode(value)


@pytest.mark.parametrize("extra",[
    {"url":"https://example.test"}, {"channel":"dps"}, {"channel":"bank"},
    {"recipient":"nobody@example.test"}, {"token":"invalid"}, {"file_id":-2},
])
def test_no_arbitrary_destinations(extra):
    with pytest.raises(ValidationError):
        Send(**dict(dict(channel="api",request_key="example_02",file_id=1),**extra))


def test_verification_does_not_accept_private_keys():
    with pytest.raises(ValidationError):
        Verification(file_id=1, key_id="demo", signature="A"*88, private_key="none",request_key="example_03")


@pytest.mark.parametrize("raw",[b"", b"PK", b"PK\x03\x04bad", b"<?xml?>", b"a"*MAX_SIZE])
def test_tax_requires_an_erp_zip(raw):
    with pytest.raises(ManagementError):
        tax_package(raw,"72000001")

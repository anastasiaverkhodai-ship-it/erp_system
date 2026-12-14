"""Offline export tests. Test-only encrypted bytes never go to an external service."""
from base64 import b64decode, b64encode
from datetime import date
from hashlib import sha256
from io import BytesIO
import json
from os import urandom
from zipfile import ZipFile

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
import pytest
from pydantic import ValidationError

from app.services.exchange_dps import Handoff, ProtectedDocument, attestation, build_handoff
from app.services.management_analysis import ManagementError
from app.services import profit_tax_xml
from app.services.profit_tax_report import build_report
from test_profit_tax_report import _view
from test_profit_tax_xml import export


COMPANY = "01234567"
PROVIDER = "tax-provider"
TARGET = "https://cabinet.tax.gov.ua/cabinet/public/api/exchange/report"


def _b64(raw):
    return b64encode(raw).decode("ascii")


def _sha(raw):
    return sha256(raw).hexdigest()


def _xml(original):
    with ZipFile(BytesIO(original)) as archive:
        return {name: archive.read(name) for name in archive.namelist()}


def _public(key):
    return key.public_key().public_bytes(serialization.Encoding.Raw, serialization.PublicFormat.Raw)


def _provider(original):
    """Independent implementation of the ERP attestation, using synthetic test keys.

    Exercise actual byte signing and encryption. These test envelopes are not
    the Ukrainian transport protocol, qualified signatures or filing receipts.
    """
    signing = Ed25519PrivateKey.generate()
    provider = Ed25519PrivateKey.generate()
    cipher = AESGCM(AESGCM.generate_key(256))
    objects, manifest = [], []
    for name, xml in sorted(_xml(original).items()):
        # A binary test prefix avoids a random first byte being mistaken for plaintext XML.
        nonce = b"\x01" + urandom(11)
        raw = nonce + cipher.encrypt(nonce, signing.sign(xml)+xml, name.encode())
        objects.append({"fname": name, "contentBase64": _b64(raw)})
        manifest.append({"fname": name, "xml_sha256": _sha(xml), "container_sha256": _sha(raw)})
    statement = {"format": "erp.dps.handoff.v1", "endpoint": TARGET, "key_id": PROVIDER,
                 "assertion": "signed_and_encrypted", "edrpou": COMPANY,
                 "zip_sha256": _sha(original), "objects": manifest}
    signed = json.dumps(statement, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode()
    client = Handoff(key_id=PROVIDER, objects=list(reversed(objects)), signature=_b64(provider.sign(signed)))
    return client, provider, signing.public_key(), cipher, signed


@pytest.fixture(autouse=True)
def stable_day(monkeypatch):
    monkeypatch.setattr(profit_tax_xml, "_today", lambda: date(2026, 12, 14))


@pytest.fixture
def package():
    return export(build_report(_view(asset=True)))[0]


@pytest.mark.parametrize("with_annex", [False, True])
def test_report_array_has_exact_fields_and_source_binding(with_annex):
    raw = export(build_report(_view(asset=with_annex)))[0]
    xml = _xml(raw)
    assert len(xml) == (3 if with_annex else 1)
    request, key, signer, cipher, signed = _provider(raw)
    assert attestation(raw, COMPANY, PROVIDER, request.objects) == signed
    result = build_handoff(raw, COMPANY, request, _public(key))
    assert result == [row.model_dump() for row in reversed(request.objects)]
    assert [row["fname"] for row in result] == sorted(xml)
    assert build_handoff(raw, COMPANY, request, _public(key)) == result
    for row in result:
        assert set(row) == {"fname", "contentBase64"}
        body = b64decode(row["contentBase64"], validate=True)
        recovered = cipher.decrypt(body[:12], body[12:], row["fname"].encode())
        signer.verify(recovered[:64], recovered[64:])
        assert recovered[64:] == xml[row["fname"]]
    assert PROVIDER not in json.dumps(result) and request.signature not in json.dumps(result)


@pytest.mark.parametrize("change", [
    "company", "provider", "key", "changed_package", "changed_archive", "not_zip",
    "damaged_signature", "tampered_container", "swapped", "missing", "duplicate_name",
    "duplicate_container", "nonstandard_base64", "invalid_base64", "raw_xml", "raw_zip",
])
def test_reject_rebinding_incomplete_or_unprotected_handoff(package, change):
    req, key, _, _, _ = _provider(package)
    owner, trusted = COMPANY, _public(key)
    a, b = req.objects[:2]
    if change == "company":
        owner = "01234568"
    elif change == "provider":
        req.key_id = "another"
    elif change == "key":
        trusted = _public(Ed25519PrivateKey.generate())
    elif change == "changed_package":
        different = export(build_report(_view(asset=True)), director="Інша тестова особа")[0]
        assert set(_xml(different)) == set(_xml(package)) and _xml(different) != _xml(package)
        package = different
    elif change == "changed_archive":
        rebuilt = BytesIO()
        with ZipFile(rebuilt, "w") as archive:
            for name, xml in reversed(list(_xml(package).items())):
                archive.writestr(name, xml)
        assert _xml(rebuilt.getvalue()) == _xml(package) and package != rebuilt.getvalue()
        package = rebuilt.getvalue()
    elif change == "not_zip":
        package = b"invalid"
    elif change == "damaged_signature":
        req.signature = _b64(bytes(64))
    elif change == "tampered_container":
        body = b64decode(a.contentBase64)
        a.contentBase64 = _b64(body[:-1] + bytes([body[-1] ^ 1]))
    elif change == "swapped":
        a.contentBase64, b.contentBase64 = b.contentBase64, a.contentBase64
    elif change == "missing":
        req.objects.pop()
    elif change == "duplicate_name":
        a.fname = b.fname
    elif change == "duplicate_container":
        a.contentBase64 = b.contentBase64
    elif change == "nonstandard_base64":
        a.contentBase64 = "Zh=="
    elif change == "invalid_base64":
        a.contentBase64 = "!!!!"
    elif change == "raw_xml":
        a.contentBase64 = _b64(_xml(package)[a.fname])
    elif change == "raw_zip":
        a.contentBase64 = _b64(package)
    else:
        raise AssertionError(change)
    if change in {"missing", "duplicate_name", "duplicate_container", "raw_xml", "raw_zip"}:
        # Even a server-approved provider cannot attest malformed envelopes.
        with pytest.raises(ManagementError):
            attestation(package, owner, req.key_id, req.objects)
    with pytest.raises(ManagementError) as fault:
        build_handoff(package, owner, req, trusted)
    assert COMPANY not in str(fault.value) and a.contentBase64 not in str(fault.value)


@pytest.mark.parametrize("public", [None, b"", bytes(31), bytes(32), b"\x01" + bytes(31)])
def test_no_implicit_or_empty_key(package, public):
    request = _provider(package)[0]
    with pytest.raises(ManagementError):
        build_handoff(package, COMPANY, request, public)


@pytest.mark.parametrize("field,value", [
    ("objects", []), ("signature", "missing"), ("public", "untrusted"),
    ("url", TARGET), ("private_key", "forbidden"), ("key_id", "not a key"),
])
def test_no_user_supplied_key_route_or_incomplete_statement(package, field, value):
    data = _provider(package)[0].model_dump()
    data[field] = value
    with pytest.raises(ValidationError):
        Handoff.model_validate(data)


def test_no_ambiguous_names_or_extra_container_fields():
    with pytest.raises(ValidationError):
        ProtectedDocument(fname="../draft.xml", contentBase64="AQID")
    with pytest.raises(ValidationError):
        ProtectedDocument(fname="01010001234567J0100129100000000120320260101.xml", contentBase64="AQID", sent=True)

"""Offline transport contract. All outbound clients are replaced before use."""
from base64 import b64encode
from dataclasses import replace
from datetime import datetime, timezone
from hashlib import sha256
import hmac
import json
from unittest.mock import Mock, call

import pytest

from app.services import exchange_transport as wire
from app.services.outbox_publisher import OutboxPublishMessage


SECRET = "test-value-for-transport-only-1234567"
PUBLIC = bytes.fromhex("d75a980182b10ab7d54bfed3c964073a0ee172f3daa62325af021a68f707511a")
EVENT = OutboxPublishMessage(
    event_id="6a004781-ee73-42ce-ab05-e5d8aeea6a55", company_id=16,
    event_type="exchange.file", aggregate_type="file", aggregate_id="21",
    payload='{"file_id":21,"kind":"Платіж"}', attempt_number=1,
)


def settings():
    return {
        "keys": {"test-key": {"public": b64encode(PUBLIC).decode(), "label": "Партнер"}},
        "api": {"label": "API", "url": "https://api.example.test:443/sync", "secret": SECRET},
        "webhook": {"label": "Web", "url": "https://notify.example.test", "secret": SECRET},
        "email": {"label": "Пошта", "host": "smtp.example.test", "login": "notifier",
                  "secret": SECRET, "from": "source@example.test", "to": "partner+erp@example.test"},
    }


@pytest.fixture(autouse=True)
def clients(monkeypatch):
    monkeypatch.delenv("ERP_EXCHANGE_CONFIG", raising=False)
    clients = Mock()
    monkeypatch.setattr(wire, "HTTPSConnection", clients.https)
    monkeypatch.setattr(wire.smtplib, "SMTP_SSL", clients.smtp)
    monkeypatch.setattr(wire.ssl, "create_default_context", clients.context)
    clients.https.return_value.getresponse.return_value.status = 204
    clients.smtp.return_value.send_message.return_value = {}
    return clients


def test_company_scoping_and_no_default_configuration(monkeypatch):
    assert wire.config(16) == ({}, {})
    other = {"api": dict(settings()["api"], url="https://other.example.test", secret="X" * 36)}
    monkeypatch.setenv("ERP_EXCHANGE_CONFIG", json.dumps({"16": settings(), "17": other}))
    keys, routes = wire.config(16)
    assert keys == {"test-key": {"label": "Партнер", "public": PUBLIC}}
    assert set(routes) == {"api", "webhook", "email"}
    assert routes["api"] == settings()["api"]
    assert wire.config(17) == ({}, other)
    assert wire.config(18) == ({}, {})
    routes["api"].clear()
    assert wire.config(16)[1]["api"] == settings()["api"]


@pytest.mark.parametrize("value", ["not-json", "null", "[]", '{"16":null}', '{"16":{"route":{}}}'])
def test_invalid_configuration_rejected(monkeypatch, value):
    monkeypatch.setenv("ERP_EXCHANGE_CONFIG", value)
    assert wire.config(16) == ({}, {})


def test_duplicate_owner_cannot_silently_change_recipient(monkeypatch):
    value = '{"16":{},"16":' + json.dumps(settings()) + "}"
    monkeypatch.setenv("ERP_EXCHANGE_CONFIG", value)
    assert wire.config(16) == ({}, {})


@pytest.mark.parametrize("channel,field,value", [
    ("api", "url", "http://host.example/path"),
    ("api", "url", "https://host.example:444/path"),
    ("api", "url", "https://host.example:/path"),
    ("api", "url", "https://user:token@host.example/path"),
    ("api", "url", "https://host.example/with space"),
    ("api", "url", "https://host.example/test\x7f"),
    ("api", "url", "https://host.example/\r\nbad"),
    ("api", "url", "https://host.example:65536"),
    ("api", "url", "https://host.example/path?secret=token"),
    ("api", "url", "https://127.0.0.1/"),
    ("webhook", "url", "https://notify.example/#bad"),
    ("webhook", "url", "https://notify.example/path\\test"),
    ("webhook", "url", "https://localhost/"),
    ("webhook", "url", "https://münchen.example/"),
    ("webhook", "label", "  "),
    ("webhook", "secret", "x"*31),
    ("api", "secret", "x"*513),
    ("api", "secret", SECRET+" trailing-part"),
    ("email", "login", "крапка"),
    ("api", "secret", SECRET+"\n"),
    ("email", "secret", " "+SECRET),
    ("email", "secret", "ї"*40),
    ("email", "host", "bad..test"),
    ("email", "login", "user\nbad"),
    ("email", "to", "a..b@example.test"),
    ("email", "to", "a@example.test,b@example.test"),
    ("email", "from", "a@example.test\nBcc: other@example.test"),
    ("email", "password", SECRET),
])
def test_bad_destination_disables_whole_company_only(monkeypatch, channel, field, value):
    invalid = settings()
    invalid[channel][field] = value
    monkeypatch.setenv("ERP_EXCHANGE_CONFIG", json.dumps({"16": invalid, "61": settings()}))
    assert wire.config(16) == ({}, {})
    assert wire.config(61)[1]["email"] == settings()["email"]


@pytest.mark.parametrize("key,public", [
    ("", PUBLIC), ("invalid key", PUBLIC), ("X"*61, PUBLIC), ("key", bytes(32)),
    ("key", b"x"*31), ("key", b"x"*33), ("key", "not-base64"),
])
def test_bad_partner_key_is_rejected(monkeypatch, key, public):
    value = public if isinstance(public, str) else b64encode(public).decode()
    invalid = dict(settings(), keys={key: {"label": "Test", "public": value}})
    monkeypatch.setenv("ERP_EXCHANGE_CONFIG", json.dumps({"16": invalid}))
    assert wire.config(16) == ({}, {})


def test_queued_destination_binds_channel_url_and_credentials():
    api = settings()["api"]
    fingerprint = wire.destination("api", api)
    assert fingerprint == wire.destination("api", dict(reversed(list(api.items()))))
    assert len(bytes.fromhex(fingerprint)) == 32
    assert fingerprint != wire.destination("webhook", api)
    assert fingerprint != wire.destination("api", dict(api, secret="x"*32))
    assert fingerprint != wire.destination("api", dict(api, url="https://elsewhere.example.test"))


def adapter(channel):
    return wire.NotificationPublisher(channel, settings()[channel])


@pytest.mark.asyncio
async def test_https_api_preserves_event_id_on_retries(clients):
    api = adapter("api")
    for number in (1, 2):
        await api.publish(message=replace(EVENT, attempt_number=number))
    tls = clients.context.return_value
    assert clients.https.call_args_list == [call("api.example.test", 443, timeout=12, context=tls)]*2
    http = clients.https.return_value
    assert http.request.call_args_list == [call("POST", "/sync", body=EVENT.payload.encode(),
        headers={"Authorization": "Bearer " + SECRET, "Content-Type": "application/json",
                 "Idempotency-Key": EVENT.event_id})]*2
    assert http.close.call_count == http.connect.call_count == 2
    clients.smtp.assert_not_called()


@pytest.mark.asyncio
async def test_timestamped_webhook_authenticates_the_exact_utf8_message(monkeypatch, clients):
    instant = datetime(2026, 12, 14, tzinfo=timezone.utc)
    clock = Mock()
    clock.now.return_value = instant
    monkeypatch.setattr(wire, "datetime", clock)
    await adapter("webhook").publish(message=EVENT)
    clock.now.assert_called_once_with(timezone.utc)
    request = clients.https.return_value.request.call_args
    assert request.args == ("POST", "/")
    headers = request.kwargs["headers"]
    body = request.kwargs["body"]
    assert body == EVENT.payload.encode("utf-8")
    stamp = str(int(instant.timestamp()))
    expected = hmac.new(SECRET.encode(), stamp.encode() + b"." + body, sha256).hexdigest()
    assert headers == {"X-ERP-Timestamp": stamp, "X-ERP-Signature": "sha256="+expected,
                       "Content-Type": "application/json", "Idempotency-Key": EVENT.event_id}
    assert SECRET not in repr(request)
    clients.https.return_value.close.assert_called_once_with()


@pytest.mark.asyncio
async def test_tls_mail_stable_identity_no_attachments_or_credentials(clients):
    mailer = adapter("email")
    for number in (1, 2):
        await mailer.publish(message=replace(EVENT, attempt_number=number))
    assert clients.smtp.call_args_list == [
        call("smtp.example.test", 465, timeout=12, context=clients.context.return_value)]*2
    smtp = clients.smtp.return_value
    assert smtp.login.call_args_list == [call("notifier", SECRET)]*2
    assert smtp.send_message.call_count == smtp.close.call_count == 2
    for sent in smtp.send_message.call_args_list:
        email = sent.args[0]
        assert email["Message-ID"] == f"<{EVENT.event_id}@example.test>"
        assert email["From"] == "source@example.test" and email["To"] == "partner+erp@example.test"
        assert not email.is_multipart() and EVENT.payload in email.get_content()
        assert SECRET not in email.as_string() and "notifier" not in email.as_string()
    clients.https.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize("status,code,permanent", [
    (301, "remote_refused", True), (401, "remote_refused", True), (403, "remote_refused", True),
    (408, "remote_refused", False), (429, "remote_busy", False), (500, "remote_refused", False),
    (503, "remote_busy", False),
])
async def test_response_policy_without_following_redirects_or_reading_content(clients, status, code, permanent):
    response = clients.https.return_value.getresponse.return_value
    response.status = status
    with pytest.raises(wire.DeliveryFailure) as error:
        await adapter("api").publish(message=EVENT)
    failure = error.value
    assert failure.code == code and failure.permanent is permanent and not failure.uncertain
    assert str(failure) == code and SECRET not in repr(failure)
    clients.https.assert_called_once()
    clients.https.return_value.request.assert_called_once()
    clients.https.return_value.close.assert_called_once_with()
    response.read.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize("channel,stage,uncertain", [
    ("api", "connect", False), ("webhook", "request", True), ("api", "getresponse", True),
    ("email", "login", False), ("email", "send_message", True),
])
async def test_timeout_before_and_after_first_possible_send(clients, channel, stage, uncertain):
    client = clients.smtp.return_value if channel == "email" else clients.https.return_value
    getattr(client, stage).side_effect = TimeoutError(SECRET)
    with pytest.raises(wire.DeliveryFailure) as error:
        await adapter(channel).publish(message=EVENT)
    failure = error.value
    assert failure.uncertain is uncertain and not failure.permanent
    assert failure.code == ("unconfirmed" if uncertain else "unavailable")
    assert str(failure) == failure.code and SECRET not in repr(failure)
    client.close.assert_called_once_with()


@pytest.mark.asyncio
@pytest.mark.parametrize("kind,status", [("auth", 535), ("message", 451), ("recipient", 550), ("recipient", 450)])
async def test_smtp_negative_reply_is_definite_and_redacted(clients, kind, status):
    smtp = clients.smtp.return_value
    if kind == "auth":
        smtp.login.side_effect = wire.smtplib.SMTPAuthenticationError(status, SECRET.encode())
    elif kind == "recipient":
        smtp.send_message.side_effect = wire.smtplib.SMTPRecipientsRefused(
            {"partner+erp@example.test": (status, SECRET.encode())})
    else:
        smtp.send_message.side_effect = wire.smtplib.SMTPDataError(status, SECRET.encode())
    with pytest.raises(wire.DeliveryFailure) as error:
        await adapter("email").publish(message=EVENT)
    failure = error.value
    assert failure.permanent is (status >= 500) and not failure.uncertain
    assert str(failure) == "mail_refused" and SECRET not in repr(failure)
    smtp.close.assert_called_once_with()


@pytest.mark.asyncio
@pytest.mark.parametrize("status", [202, 429])
async def test_close_cannot_replace_known_delivery_result(clients, status):
    http = clients.https.return_value
    http.getresponse.return_value.status = status
    http.close.side_effect = OSError(SECRET)
    if status == 202:
        await adapter("api").publish(message=EVENT)
    else:
        with pytest.raises(wire.DeliveryFailure, match="remote_busy"):
            await adapter("api").publish(message=EVENT)
    http.close.assert_called_once_with()


@pytest.mark.asyncio
@pytest.mark.parametrize("channel", ["api", "email"])
async def test_tls_initialization_failure_is_safe_to_retry(clients, channel):
    clients.context.side_effect = OSError(SECRET)
    with pytest.raises(wire.DeliveryFailure) as error:
        await adapter(channel).publish(message=EVENT)
    failure = error.value
    assert not failure.uncertain and not failure.permanent
    assert str(failure) == "unavailable" and SECRET not in repr(failure)
    clients.https.assert_not_called()
    clients.smtp.assert_not_called()

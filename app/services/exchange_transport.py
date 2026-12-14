"""Server-managed destinations. Only an explicit worker can deliver metadata notifications."""
import asyncio
from contextlib import suppress
from datetime import datetime, timezone
from email.message import EmailMessage
from hashlib import sha256
import hmac
from http.client import HTTPSConnection
import json
import os
import re
import smtplib
import ssl
from urllib.parse import urlsplit

from app.services.exchange_data import _pairs
from app.services.exchange_documents import canonical, decode, digest, valid
from app.services.outbox_publisher import OutboxPublishMessage


def _host(host):
    return isinstance(host, str) and len(host) <= 253 and re.fullmatch(
        r"(?:[a-zA-Z0-9](?:[A-Za-z0-9-]{0,61}[a-zA-Z0-9])?[.])+[a-zA-Z]{2,63}", host)


def _mailbox(value):
    return isinstance(value, str) and not value.startswith(".") and ".." not in value and ".@" not in value and re.fullmatch(r"[A-Za-z0-9._+-]{1,64}@[-.a-zA-Z0-9]{3,189}", value) and _host(value.split("@")[1])


def _label(row):
    label = row["label"]
    valid(type(label) is str and label.strip() and label.isprintable() and len(label) <= 70)


def config(cid):
    """Malformed operator configuration fails closed without echoing any secret."""
    try:
        values = json.loads(os.environ.get("ERP_EXCHANGE_CONFIG", "{}"), object_pairs_hook=_pairs)
        conf = values.get(str(cid), {})
        keys, routes = {}, {}
        valid(set(conf) <= {"keys","api","webhook","email"})
        for key, row in conf.get("keys", {}).items():
            valid(re.fullmatch(r"[A-Za-z0-9._-]{1,60}", key))
            _label(row)
            valid(set(row) in ({"label","public"}, {"label","public","edrpou"}))
            public = decode(row["public"], 32)
            valid(any(public) and public != b"\x01"+bytes(31))
            keys[key] = dict(label=row["label"], public=public)
            if "edrpou" in row:
                valid(re.fullmatch(r"[0-9]{8}", row["edrpou"]))
                keys[key]["edrpou"] = row["edrpou"]
        for channel in ("webhook","api","email"):
            if channel not in conf:
                continue
            row = conf[channel]
            _label(row)
            valid(type(row["secret"]) is str and row["secret"].isascii() and row["secret"].isprintable()
                  and 32 <= len(row["secret"]) <= 512 and row["secret"].strip() == row["secret"])
            if channel == "email":
                valid(set(row) == {"label","host","from","to","login","secret"})
                valid(_host(row["host"]) and _mailbox(row["from"]) and _mailbox(row["to"]))
                valid(type(row["login"]) is str and row["login"].isascii() and row["login"].isprintable() and row["login"])
            else:
                valid(set(row) == {"label","url","secret"})
                valid(channel != "api" or " " not in row["secret"])
                url = row["url"]
                valid(type(url) is str and url.isascii() and url.isprintable() and len(url)<1024 and all(ord(x)>32 for x in url))
                parsed = urlsplit(url)
                valid(parsed.scheme == "https" and _host(parsed.hostname) and parsed.port in (None, 443)
                      and not parsed.netloc.endswith(":") and not parsed.username and not parsed.password and "@" not in parsed.netloc
                      and not parsed.fragment and not parsed.query and "\\" not in url)
            routes[channel] = row
        return keys, routes
    except (AttributeError, TypeError, ValueError, KeyError, RecursionError, UnicodeError):
        return {}, {}


def destination(channel, row):
    # A config or credential change must not redirect an existing queued message.
    return digest(canonical([channel, row]))


class DeliveryFailure(Exception):
    def __init__(self, code, uncertain=False, permanent=False):
        super().__init__(code)
        self.code, self.uncertain, self.permanent = code, uncertain, permanent


class NotificationPublisher:
    """Implements the ERP OutboxPublisher interface. Never includes the original bytes."""

    def __init__(self, channel, row):
        self.channel, self.row = channel, row

    async def publish(self, *, message: OutboxPublishMessage):
        await asyncio.to_thread(self._send, message)

    def _send(self, msg):
        row = self.row
        started = False
        client = None
        try:
            context = ssl.create_default_context()
            if self.channel == "email":
                mail = EmailMessage()
                mail["Message-ID"] = f'<{msg.event_id}@{row["from"].split("@")[1]}>'
                mail["Subject"] = "ERP · Новий запис обміну"
                mail["From"], mail["To"] = row["from"], row["to"]
                mail.set_content("В ERP доступний запис обміну. Перевірте його в панелі обміну.\n\n"+msg.payload)
                client = smtplib.SMTP_SSL(row["host"], 465, context=context, timeout=12)
                client.login(row["login"], row["secret"])
                started = True
                client.send_message(mail)
                return
            url = urlsplit(row["url"])
            client = HTTPSConnection(url.hostname, 443, timeout=12, context=context)
            body = msg.payload.encode()
            headers = {"Content-Type":"application/json", "Idempotency-Key":msg.event_id}
            if self.channel == "api":
                headers["Authorization"] = "Bearer " + row["secret"]
            else:
                stamp = str(int(datetime.now(timezone.utc).timestamp()))
                headers["X-ERP-Timestamp"] = stamp
                headers["X-ERP-Signature"] = "sha256="+hmac.new(row["secret"].encode(),
                    stamp.encode()+b"."+body, sha256).hexdigest()
            client.connect()
            started = True
            client.request("POST", url.path or "/", body=body, headers=headers)
            status = client.getresponse().status
            if not 200 <= status < 300:
                raise DeliveryFailure("remote_busy" if status in (429, 503) else "remote_refused",
                                      permanent=status not in (408, 429) and status < 500)
        except DeliveryFailure:
            raise
        except smtplib.SMTPRecipientsRefused as error:
            codes = [item[0] for item in error.recipients.values()]
            raise DeliveryFailure("mail_refused", permanent=bool(codes) and all(c >= 500 for c in codes)) from None
        except smtplib.SMTPResponseException as error:
            raise DeliveryFailure("mail_refused", permanent=error.smtp_code >= 500) from None
        except Exception:
            raise DeliveryFailure("unconfirmed" if started else "unavailable", uncertain=started) from None
        finally:
            if client:
                with suppress(Exception):
                    client.close()

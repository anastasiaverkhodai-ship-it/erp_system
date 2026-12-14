"""Offline export of a DPS /report request body. No submission or filing state changes.

Only the designated provider can attest that a transport container contains
the corresponding signed, encrypted XML. ERP verifies the provider's Ed25519
attestation, not the contents of the opaque container or a taxpayer's QES.
"""
from io import BytesIO
from typing import Annotated
from zipfile import ZipFile

from pydantic import Field

from app.schemas.exchange import Signer
from app.schemas.profit_tax import StrictInput
from app.services.exchange_documents import MAX_SIZE, canonical, decode, digest, tax_package, valid, verify


REPORT_URL = "https://cabinet.tax.gov.ua/cabinet/public/api/exchange/report"


class ProtectedDocument(StrictInput):
    fname: Annotated[str, Field(pattern=r"^[0-9]{14}J01[0-9]{5}[0-9]{21}\.xml$")]
    contentBase64: Annotated[str, Field(min_length=4, max_length=4 * ((MAX_SIZE + 2) // 3))]


class Handoff(StrictInput):
    key_id: Signer
    objects: Annotated[list[ProtectedDocument], Field(min_length=1, max_length=3)]
    signature: Annotated[str, Field(min_length=88, max_length=88)]


def attestation(original: bytes, edrpou: str, key_id: str, objects: list[ProtectedDocument]) -> bytes:
    """Canonical provider statement. Use only after actually signing and encrypting each XML."""
    valid(isinstance(original, bytes) and 0 < len(original) <= MAX_SIZE)
    names = tax_package(original, edrpou)
    valid(sorted(item.fname for item in objects) == names,
          "Звірте імена та комплект документів із початковим пакетом.")
    # Use the exact validated XML bytes, including their encoding and line endings.
    with ZipFile(BytesIO(original)) as archive:
        sources = {name: archive.read(name) for name in names}
    items = []
    containers = set()
    for item in sorted(objects, key=lambda x: x.fname):
        raw = decode(item.contentBase64)
        # Catch obvious accidental substitutions. Only the provider can validate
        # the protected transport format and recipient without exposing keys.
        valid(not raw.lstrip().startswith((b"<", b"PK\x03\x04", b"\xef\xbb\xbf<"))
              and not any(xml in raw for xml in sources.values()),
              "Передайте захищені контейнери провайдера окремо для кожного документа.")
        container_hash = digest(raw)
        valid(container_hash not in containers, "Кожен документ потребує власного контейнера.")
        containers.add(container_hash)
        items.append(dict(fname=item.fname, xml_sha256=digest(sources[item.fname]),
                          container_sha256=container_hash))
    return canonical(dict(format="erp.dps.handoff.v1", endpoint=REPORT_URL,
                          assertion="signed_and_encrypted", key_id=key_id,
                          edrpou=edrpou, zip_sha256=digest(original), objects=items))


def build_handoff(original: bytes, edrpou: str, request: Handoff, public: bytes) -> list[dict]:
    """The trusted provider key comes from the operator's per-company configuration."""
    valid(isinstance(public, bytes) and len(public) == 32 and any(public)
          and public != b"\x01" + bytes(31), "Перевірте ключ провайдера податкової звітності.")
    signature = decode(request.signature, 64)
    objects = sorted(request.objects, key=lambda item: item.fname)
    statement = attestation(original, edrpou, request.key_id, objects)
    verify(public, signature, statement)
    return [{"fname": item.fname, "contentBase64": item.contentBase64} for item in objects]

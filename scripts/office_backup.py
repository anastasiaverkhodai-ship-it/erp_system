"""Authenticated backups for one private Office cluster.

A v1 archive is an authenticated header, AES-256-GCM encrypted tar.gz and a
16-byte tag. The separately protected recovery.key must never accompany an
archive to an untrusted destination. The broker owns the files.
"""
from contextlib import contextmanager
from datetime import datetime, timezone
import argparse
import fcntl
import gzip
import hashlib
import os
from pathlib import Path
import re
import secrets
import shutil
import stat
import struct
import tarfile
import tempfile

from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

from app.release import private_directory
from scripts.first_db import LocalDB, _ADMIN


class BackupError(RuntimeError):
    """Fixed diagnostic codes only. No passwords, DB output or file names."""


class BackupBusy(BackupError):
    pass


_MAGIC = b"ERP-PG16-V1"
_HEADER = struct.Struct(">11s12sQQ22s")  # magic, nonce, system id, unpacked bytes, UTC
_FILE = re.compile(r"office-(\d{8}T\d{12}Z)-[a-f0-9]{12}\.erpbackup")
_STAMP = "%Y%m%dT%H%M%S%fZ"
_BLOCK = 1024 * 1024
_TAG = 16


def _check(ok, code="invalid_backup"):
    if not ok:
        raise BackupError(code)


def _root(db):
    _check(type(db) is LocalDB and db.database == "erp_workspace", "wrong_installation")
    root = db.directory.parent
    _check(root.name == "Office" and db.directory == root / "cluster", "wrong_installation")
    private_directory(root)
    return root


def _file(path):
    info = path.lstat()
    _check(stat.S_ISREG(info.st_mode) and info.st_nlink == 1 and info.st_uid == os.geteuid()
           and stat.S_IMODE(info.st_mode) == 0o600, "private_file_required")
    return info.st_size


def _key(path):
    _check(_file(path) == 32, "invalid_key")
    return path.read_bytes()


def _sync(directory):
    fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


@contextmanager
def _exclusive(folder):
    folder.mkdir(mode=0o700, exist_ok=True)
    private_directory(folder)
    fd = os.open(folder, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise BackupBusy("busy") from None
        yield
    finally:
        os.close(fd)


def _space(directory, needed):
    _check(shutil.disk_usage(directory).free >= needed + 256 * _BLOCK, "low_space")


def _new_file(path):
    return os.fdopen(os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY | os.O_NOFOLLOW, 0o600), "wb")


def _archives(folder):
    return sorted(p for p in folder.iterdir() if _FILE.fullmatch(p.name))


def _ensure_key(root, folder):
    path = root / "recovery.key"
    if not os.path.lexists(path):
        _check(not _archives(folder), "missing_key")
        with _new_file(path) as out:
            out.write(secrets.token_bytes(32))
            out.flush()
            os.fsync(out.fileno())
        _sync(root)
    return _key(path)


def _verify_pg(db, pg):
    _check(not any(item.is_symlink() for item in pg.rglob("*")))
    db._run(db.bin / "pg_verifybackup", "--quiet", "--exit-on-error", pg, timeout=1800)
    return int(db._identity(pg))


def _seal(directory, output, key, identity, stamp):
    size = sum(f.stat().st_size for f in directory.rglob("*") if f.is_file())
    nonce = secrets.token_bytes(12)
    header = _HEADER.pack(_MAGIC, nonce, identity, size, stamp.encode("ascii"))
    cipher = Cipher(algorithms.AES(key), modes.GCM(nonce)).encryptor()
    cipher.authenticate_additional_data(header)
    with _new_file(output) as out:
        out.write(header)

        class Writer:
            def write(self, block):
                out.write(cipher.update(block))
                return len(block)

        with gzip.GzipFile(filename="", mode="wb", compresslevel=2, fileobj=Writer(), mtime=0) as compressed:
            with tarfile.open(fileobj=compressed, mode="w|") as archive:
                archive.add(directory / "instance.json", arcname="instance.json")
                archive.add(directory / "pg", arcname="pg")
        out.write(cipher.finalize() + cipher.tag)
        out.flush()
        os.fsync(out.fileno())


def _authenticate(path, key, dest=None):
    """Stream through the entire file. Never parse plaintext before checking the tag."""
    length = _file(path)
    remaining = length - _HEADER.size - _TAG
    _check(remaining > 0)
    with path.open("rb") as source:
        header = source.read(_HEADER.size)
        magic, nonce, identity, unpacked, stamp = _HEADER.unpack(header)
        _check(magic == _MAGIC and identity > 0 and unpacked > 0)
        if match := _FILE.fullmatch(path.name):
            _check(match[1].encode("ascii") == stamp)
        digest = hashlib.sha256(header)
        cipher = Cipher(algorithms.AES(key), modes.GCM(nonce)).decryptor()
        cipher.authenticate_additional_data(header)
        while remaining:
            encrypted = source.read(min(remaining, _BLOCK))
            _check(encrypted)
            digest.update(encrypted)
            plaintext = cipher.update(encrypted)
            if dest is not None:
                dest.write(plaintext)
            remaining -= len(encrypted)
        tag = source.read(_TAG)
        _check(len(tag) == _TAG and not source.read(1))
        digest.update(tag)
        cipher.finalize_with_tag(tag)
    return dict(bytes=length, sha256=digest.hexdigest()), identity, unpacked


def _report(path, count, details):
    stamp = datetime.strptime(_FILE.fullmatch(path.name)[1], _STAMP).replace(tzinfo=timezone.utc)
    return dict(count=count, filename=path.name, last_at=stamp.isoformat(), **details)


def backup_status(db):
    """Authenticate the latest archive before showing the success indicator."""
    try:
        root = _root(db)
        folder = root / "Backups"
        paths = []
        if os.path.lexists(folder):
            private_directory(folder)
            paths = _archives(folder)
        if not paths:
            return dict(count=0, filename=None, bytes=0, sha256=None, last_at=None)
        details, identity, _ = _authenticate(paths[-1], _key(root / "recovery.key"))
        _check(identity == int(db.identity), "wrong_installation")
        return _report(paths[-1], len(paths), details)
    except BackupError:
        raise
    except Exception:
        raise BackupError("verification_failed") from None


def _publish_cloud(source, final, key, details, identity):
    """Only ciphertext reaches the persistent volume. Verify the copy before publication."""
    folder = final.parent
    _space(folder, details["bytes"])
    temporary = folder / (".sealed-" + secrets.token_hex(16))
    out = _new_file(temporary)
    try:
        with out, source.open("rb") as incoming:
            shutil.copyfileobj(incoming, out, length=_BLOCK)
            out.flush()
            os.fsync(out.fileno())
        copied, system_id, _ = _authenticate(temporary, key)
        _check(copied == details and system_id == identity)
        _space(folder, 0)
        os.link(temporary, final)
    finally:
        temporary.unlink(missing_ok=True)


def make_backup(db):
    """Publish only a complete, verified archive. No expiry or automatic deletion."""
    try:
        root = _root(db)
        folder = root / "Backups"
        with _exclusive(folder):
            # Reconstruct the connection from the verified installation marker.
            # Ignore all inherited DSNs, command parameters and database overrides.
            local = LocalDB(root, db.bin)
            _check(local._load() == "ready" and local.identity == db.identity
                   and local.configured(), "wrong_installation")
            size = local._sql("""
                SELECT sum(pg_database_size(datname)) FROM pg_database
                HAVING bool_and(datname IN ('erp_workspace','postgres','template0','template1'))
                    AND NOT EXISTS (SELECT FROM pg_tablespace WHERE spcname NOT IN ('pg_default','pg_global'))
            """)
            _check(size.isdigit(), "wrong_installation")
            cloud = os.environ.get("ERP_TEAM_CLOUD") == "1"
            scratch = Path("/tmp").resolve(strict=True) if cloud else root
            _space(scratch, int(size) * 2 + 96 * _BLOCK)
            if cloud:
                _space(folder, 0)
            key = _ensure_key(root, folder)
            paths = _archives(folder)
            if paths:
                # A misplaced key or a corrupt prior copy must not look like a healthy archive set.
                _, previous, _ = _authenticate(paths[-1], key)
                _check(previous == int(local.identity), "wrong_installation")
            with tempfile.TemporaryDirectory(prefix=".staging-", dir=scratch) as temp:
                stage = Path(temp)
                private_directory(stage)
                bundle = stage / "bundle"
                bundle.mkdir(mode=0o700)
                pg = bundle / "pg"
                local._run(local.bin / "pg_basebackup", "-w", "-D", pg, "--format=plain",
                           "--wal-method=stream", "--checkpoint=fast", "--manifest-checksums=SHA256",
                           env={**local.env, "PGPASSWORD": local.keys[_ADMIN]}, timeout=1800)
                identity = _verify_pg(local, pg)
                _check(identity == int(local.identity), "wrong_installation")
                local._save("ready", bundle)
                target = stage / "backup"
                stamp = datetime.now(timezone.utc).strftime(_STAMP)
                _seal(bundle, target, key, identity, stamp)
                details, checked, _ = _authenticate(target, key)
                _check(checked == identity)
                final = folder / f"office-{stamp}-{secrets.token_hex(6)}.erpbackup"
                _check(not paths or paths[-1].name < final.name, "clock_changed")
                if cloud:
                    _publish_cloud(target, final, key, details, identity)
                else:
                    os.link(target, final)  # Atomic no-replace publication on this filesystem.
                    target.unlink()
                _sync(folder)
                return _report(final, len(paths) + 1, details)
    except BackupError:
        raise
    except Exception:
        raise BackupError("creation_failed") from None


def _unpack(archive, target, size):
    with tarfile.open(archive, "r:gz") as stream:
        seen = set()
        for member in stream:
            name = Path(member.name)
            _check(name.parts and not name.is_absolute() and ".." not in name.parts and name not in seen
                   and (name.parts[0] == "pg" or name.parts == ("instance.json",))
                   and (member.isfile() or member.isdir()))
            seen.add(name)
            size -= member.size
            _check(size >= 0)
            stream.extract(member, target, filter="data")
            (target / name).chmod(0o700 if member.isdir() else 0o600)
        _check(size == 0)


def restore_backup(archive: Path, key_file: Path, destination: Path, pg_bin: Path):
    """Restore a trusted archive to a NEW Office directory. Never replace or start a live cluster."""
    try:
        private_directory(destination.parent)
        _check(destination.name == "Office" and not os.path.lexists(destination)
               and destination != Path.home() / "Library/Application Support/ERP UA/Office",
               "new_destination_required")
        key = _key(key_file)
        _space(destination.parent, _file(archive))
        with tempfile.TemporaryDirectory(prefix=".restore-", dir=destination.parent) as temp:
            stage = Path(temp)
            compressed = stage / "contents"
            with _new_file(compressed) as out:
                _, identity, unpacked = _authenticate(archive, key, out)
            _space(stage, unpacked)
            probe = LocalDB(stage, pg_bin)
            recovered = probe.directory
            recovered.mkdir(mode=0o700)
            _unpack(compressed, recovered, unpacked)
            _check(_verify_pg(probe, probe.data) == identity)
            _check(probe._load() == "ready" and int(probe.identity) == identity)
            # The restored server must not bind to the source socket. LocalDB
            # validates this override and the data directory again on startup.
            socket_dir = destination / "cluster"
            with (recovered / "pg/postgresql.auto.conf").open("a", encoding="utf-8") as conf:
                conf.write(f"\nunix_socket_directories = '{socket_dir}'\n")
                conf.flush()
                os.fsync(conf.fileno())
            destination.mkdir(mode=0o700)
            local = LocalDB(destination, pg_bin)
            recovered.rename(local.directory)
            _sync(destination)
            _sync(destination.parent)
            _check(local._load() == "ready" and int(local.identity) == identity)
            return local
    except BackupError:
        raise
    except Exception:
        raise BackupError("restore_failed") from None


def main(argv=None):
    """Administrator recovery rehearsal. Accept no database address or password."""
    parser = argparse.ArgumentParser(description="Відновлення в окремий новий каталог Office.")
    parser.add_argument("--archive", required=True, type=Path)
    parser.add_argument("--key-file", required=True, type=Path)
    parser.add_argument("--destination", required=True, type=Path)
    args = parser.parse_args(argv)
    try:
        restore_backup(args.archive, args.key_file, args.destination, Path("/opt/homebrew/opt/postgresql@16/bin"))
    except BackupError:
        print("Відновлення зупинено. Перевірте архів, ключ, місце та права на новий каталог.")
        return 1
    print("Окрему копію відновлено. Сервер копії зупинено. Перед переходом звірте дані.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

"""Versioned authenticated backup stream (14 §6.3). No plaintext backup files."""

from __future__ import annotations

import base64
import hashlib
import hmac
import os
import struct
import tarfile
from dataclasses import dataclass
from pathlib import Path
from typing import BinaryIO, cast

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.hkdf import HKDF

from datafoundation.config import Secret

BLOCK = 4 * 1024 * 1024
MAGIC = b"DFBK1\0"
FRAME = struct.Struct(">BI12s")
FILES = ("meta.dump.enc", "lake.tar.enc", "files.tar.enc")


class BackupError(Exception):
    """Safe, categorized backup error."""


def key_bytes(key: Secret) -> bytes:
    try:
        raw = base64.b64decode(key.reveal(), validate=True)
    except ValueError:
        raise BackupError("invalid_backup_key") from None
    if len(raw) != 32:
        raise BackupError("invalid_backup_key")
    return raw


def derive(key: Secret, info: bytes) -> bytes:
    return HKDF(algorithm=hashes.SHA256(), length=32, salt=b"datafoundation", info=info).derive(
        key_bytes(key)
    )


def manifest_sig(key: Secret, data: bytes) -> str:
    return hmac.new(derive(key, b"df/backup/manifest/v1"), data, hashlib.sha256).hexdigest()


def master_id(key: Secret) -> str:
    return hmac.new(key_bytes(key), b"df/backup/master-id/v1", hashlib.sha256).hexdigest()[:32]


def _aad(name: str, index: int, final: bool) -> bytes:
    return name.encode("utf-8") + b"\0" + struct.pack(">QB", index, int(final))


@dataclass(frozen=True)
class Digest:
    plaintext_sha256: str
    ciphertext_sha256: str
    plaintext_bytes: int
    ciphertext_bytes: int


class EncryptWriter:
    """File-like stream target; every frame has fresh nonce and authenticated final marker."""

    def __init__(self, target: BinaryIO, name: str, key: Secret) -> None:
        self.target = target
        self.name = name
        self.cipher = AESGCM(derive(key, b"df/backup/v1"))
        self.buffer = bytearray()
        self.index = 0
        self.plain_hash = hashlib.sha256()
        self.cipher_hash = hashlib.sha256()
        self.plain_len = 0
        self.cipher_len = 0
        self._closed = False
        self._emit(MAGIC)

    def _emit(self, data: bytes) -> None:
        self.target.write(data)
        self.cipher_hash.update(data)
        self.cipher_len += len(data)

    def _frame(self, data: bytes, final: bool) -> None:
        nonce = os.urandom(12)
        encrypted = self.cipher.encrypt(nonce, data, _aad(self.name, self.index, final))
        self._emit(FRAME.pack(int(final), len(encrypted), nonce))
        self._emit(encrypted)
        self.index += 1
        self.plain_hash.update(data)
        self.plain_len += len(data)

    def write(self, data: bytes) -> int:
        if self._closed:
            raise BackupError("backup_stream_closed")
        self.buffer.extend(data)
        while len(self.buffer) >= BLOCK:
            self._frame(bytes(self.buffer[:BLOCK]), False)
            del self.buffer[:BLOCK]
        return len(data)

    def flush(self) -> None:
        self.target.flush()

    def finish(self) -> Digest:
        if self._closed:
            raise BackupError("backup_stream_closed")
        self._frame(bytes(self.buffer), True)
        self.buffer.clear()
        self._closed = True
        self.target.flush()
        os.fsync(self.target.fileno())
        return Digest(
            self.plain_hash.hexdigest(),
            self.cipher_hash.hexdigest(),
            self.plain_len,
            self.cipher_len,
        )


def decrypt(source: BinaryIO, name: str, key: Secret, target: BinaryIO | None = None) -> Digest:
    cipher = AESGCM(derive(key, b"df/backup/v1"))
    plain_hash = hashlib.sha256()
    cipher_hash = hashlib.sha256()
    plain_len = 0
    cipher_len = 0
    index = 0

    def read_exact(n: int) -> bytes:
        nonlocal cipher_len
        data = source.read(n)
        if len(data) != n:
            raise BackupError("backup_truncated")
        cipher_hash.update(data)
        cipher_len += n
        return data

    if read_exact(len(MAGIC)) != MAGIC:
        raise BackupError("backup_format_invalid")
    try:
        while True:
            final, size, nonce = FRAME.unpack(read_exact(FRAME.size))
            if final not in (0, 1) or not 16 <= size <= BLOCK + 16:
                raise BackupError("backup_frame_invalid")
            if not final and size != BLOCK + 16:
                raise BackupError("backup_frame_invalid")
            data = cipher.decrypt(nonce, read_exact(size), _aad(name, index, bool(final)))
            plain_hash.update(data)
            plain_len += len(data)
            index += 1
            if target is not None:
                target.write(data)
            if final:
                if source.read(1):
                    raise BackupError("backup_trailing_bytes")
                break
    except InvalidTag:
        raise BackupError("backup_authentication_failed") from None
    return Digest(plain_hash.hexdigest(), cipher_hash.hexdigest(), plain_len, cipher_len)


def safe_tar(source: Path, writer: EncryptWriter) -> int:
    """Stream regular files and dirs only; reject special links/devices."""
    count = 0

    def check(info: tarfile.TarInfo) -> tarfile.TarInfo:
        nonlocal count
        if not (info.isdir() or info.isfile()):
            raise BackupError("backup_special_file")
        if info.isfile():
            count += 1
        return info

    if not source.is_dir() or source.is_symlink():
        raise BackupError("backup_data_dir_invalid")
    with tarfile.open(fileobj=cast(BinaryIO, writer), mode="w|", format=tarfile.PAX_FORMAT) as tar:
        tar.add(source, arcname=source.name, filter=check)
    return count


def extract_tar(source: Path, target: Path, expected: str) -> None:
    with tarfile.open(source, mode="r:") as tar:
        members = tar.getmembers()
        for member in members:
            parts = Path(member.name).parts
            if (
                not parts
                or parts[0] != expected
                or ".." in parts
                or not (member.isdir() or member.isfile())
            ):
                raise BackupError("backup_archive_path_invalid")
        tar.extractall(target, members=members, filter="data")

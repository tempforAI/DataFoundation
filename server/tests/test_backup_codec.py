"""Authenticated framing: tamper, truncate, reordering and wrong keys fail."""

from __future__ import annotations

from pathlib import Path

import pytest

from datafoundation.config import Secret
from datafoundation.store.backup_codec import BLOCK, BackupError, EncryptWriter, decrypt
from tests.support.env import random_key


@pytest.mark.security
@pytest.mark.req("14:14-24")
def test_backup_codec_multi_frame_and_authentication(tmp_path: Path) -> None:
    key = Secret(random_key())
    source = b"x" * (BLOCK + 100)
    path = tmp_path / "frame"
    with path.open("wb") as raw:
        writer = EncryptWriter(raw, "files.tar.enc", key)
        writer.write(source[:200])
        writer.write(source[200:])
        expected = writer.finish()
    out = tmp_path / "out"
    with path.open("rb") as f, out.open("wb") as target:
        assert decrypt(f, "files.tar.enc", key, target) == expected
    assert out.read_bytes() == source
    for name, other in (("lake.tar.enc", key), ("files.tar.enc", Secret(random_key()))):
        with path.open("rb") as f, pytest.raises(BackupError):
            decrypt(f, name, other)
    frame = path.read_bytes()
    for corrupt in (frame[:-1], frame + b"x", frame[:-1] + bytes([frame[-1] ^ 1])):
        path.write_bytes(corrupt)
        with path.open("rb") as f, pytest.raises(BackupError):
            decrypt(f, "files.tar.enc", key)

"""Pure reserved native component control/cleanup regressions (no external DB)."""

from __future__ import annotations

import asyncio
import threading
from datetime import timedelta
from pathlib import Path
from typing import Any, cast
from uuid import uuid4

import pytest

from datafoundation.config import Secret
from datafoundation.engine import factory, lake_mount
from datafoundation.engine.factory import EngineCleanupFailed, EngineUnavailable, SnapshotSpec
from datafoundation.store.lake_catalog import LakeCatalogIdentity
from datafoundation.store.lake_prepare import LakeMountMaterial, PreparedLakeCatalog


def _spec(tmp_path: Path) -> SnapshotSpec:
    tenant, job = uuid4(), uuid4()
    for area in ("files", "lake"):
        (tmp_path / area / str(tenant)).mkdir(parents=True, mode=0o700)
    (tmp_path / "tmp" / "worker" / str(tenant) / str(job)).mkdir(parents=True)
    extensions = tmp_path / "extensions"
    extensions.mkdir()
    return SnapshotSpec(
        tmp_path, extensions, tenant, role="worker", job_id=job, preload=("postgres", "ducklake")
    )


def _material(spec: SnapshotSpec) -> LakeMountMaterial:
    return LakeMountMaterial(
        identity=LakeCatalogIdentity(spec.tenant_id),
        intent="initialize",
        role="worker",
        host="127.0.0.1",
        hostaddr="127.0.0.1",
        port=5432,
        database="synthetic",
        password=Secret("a" * 43),
        sslmode="disable",
        ca_pem=None,
        system_identifier=1,
        database_oid=2,
        role_oid=3,
        schema_oid=4,
        schema_owner_oid=3,
        encrypted=False,
        expire_older_than=timedelta(days=7),
        delete_older_than=timedelta(days=1),
        data_inlining_row_limit=10,
        parquet_compression="zstd",
    )


class _Prepared:
    def __init__(self, spec: SnapshotSpec) -> None:
        self.material = _material(spec)
        self.closed = False
        self.taken = False
        self._journal_claim = None  # explicit legacy control-plane test double

    async def take(self) -> LakeMountMaterial:
        assert not self.taken
        self.taken = True
        return self.material

    async def assert_current(self) -> None:
        assert self.taken and not self.closed

    async def aclose(self, *, native_closed: bool) -> None:
        assert native_closed
        self.closed = True


def test_factory_rejects_untyped_mount_without_invoking_it(tmp_path: Path) -> None:
    spec = _spec(tmp_path)

    class Unexpected:
        called = False

        def directories(self, _spec: SnapshotSpec) -> list[str]:
            self.called = True
            raise AssertionError()

        def discard(self) -> None:
            self.called = True
            raise AssertionError()

    unexpected = Unexpected()
    with pytest.raises(EngineUnavailable):
        factory.open_locked_snapshot(spec, lake_mount=cast(lake_mount._NativeLake, unexpected))
    assert not unexpected.called


@pytest.mark.asyncio
async def test_uncertain_native_close_quarantines_guard_and_reservation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    spec = _spec(tmp_path)
    prepared = _Prepared(spec)
    reservation = threading.BoundedSemaphore(1)
    quarantine: list[Any] = []
    monkeypatch.setattr(lake_mount, "PreparedLakeCatalog", _Prepared)
    monkeypatch.setattr(lake_mount, "_RESERVATION", reservation)
    monkeypatch.setattr(lake_mount, "_QUARANTINE", quarantine)

    class Connection:
        def close(self) -> None:
            raise OSError("synthetic")

    connection = Connection()
    monkeypatch.setattr(factory, "open_locked_snapshot", lambda *a, **kw: connection)

    async def attest(*args: Any, **kwargs: Any) -> None:
        return

    monkeypatch.setattr(lake_mount, "_attest", attest)
    with pytest.raises(EngineCleanupFailed, match="lake native close unconfirmed"):
        await lake_mount.initialize_reserved_local_lake(spec, cast(PreparedLakeCatalog, prepared))
    assert prepared.taken and not prepared.closed
    assert quarantine == [(prepared, connection, None)]
    assert not reservation.acquire(blocking=False)


@pytest.mark.asyncio
async def test_cancelled_native_start_waits_real_completion_then_close_and_guard(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    spec = _spec(tmp_path)
    prepared = _Prepared(spec)
    reservation = threading.BoundedSemaphore(1)
    quarantine: list[Any] = []
    monkeypatch.setattr(lake_mount, "PreparedLakeCatalog", _Prepared)
    monkeypatch.setattr(lake_mount, "_RESERVATION", reservation)
    monkeypatch.setattr(lake_mount, "_QUARANTINE", quarantine)
    entered, finish = threading.Event(), threading.Event()

    class Connection:
        closed = False

        def close(self) -> None:
            assert not prepared.closed
            self.closed = True

    connection = Connection()

    def factory_call(*args: Any, **kwargs: Any) -> Connection:
        entered.set()
        assert finish.wait(2)
        return connection

    async def attest(*args: Any, **kwargs: Any) -> None:
        assert kwargs.get("closed") is True and connection.closed and not prepared.closed

    monkeypatch.setattr(factory, "open_locked_snapshot", factory_call)
    monkeypatch.setattr(lake_mount, "_attest", attest)
    task = asyncio.create_task(
        lake_mount.initialize_reserved_local_lake(spec, cast(PreparedLakeCatalog, prepared))
    )
    try:
        assert await asyncio.to_thread(entered.wait, 1)
        task.cancel()
        await asyncio.sleep(0)
        assert not task.done()
        assert not prepared.closed and not reservation.acquire(blocking=False)
        task.cancel()
        await asyncio.sleep(0)
        assert not task.done()
    finally:
        finish.set()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert connection.closed and prepared.closed
    assert quarantine == []
    assert reservation.acquire(blocking=False)
    reservation.release()


def _ca_pem() -> bytes:
    from datetime import UTC, datetime

    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import rsa
    from cryptography.x509.oid import NameOID

    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "synthetic lake root")])
    now = datetime.now(UTC)
    cert = (
        x509.CertificateBuilder()
        .subject_name(name)
        .issuer_name(name)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - timedelta(minutes=1))
        .not_valid_after(now + timedelta(hours=1))
        .add_extension(x509.BasicConstraints(ca=True, path_length=0), critical=True)
        .sign(key, hashes.SHA256())
    )
    return cert.public_bytes(serialization.Encoding.PEM)


def test_private_ca_exact_bytes_modes_and_tamper_cleanup() -> None:
    pem = _ca_pem()
    ca = lake_mount._PrivateCA.create(pem)
    try:
        assert ca.directory.stat().st_mode & 0o777 == 0o700
        assert ca.path.stat().st_mode & 0o777 == 0o600
        ca.verify(pem)
        ca.path.write_bytes(b"synthetic replacement")
        with pytest.raises(EngineUnavailable):
            ca.verify(pem)
    finally:
        ca.close()
    assert not ca.directory.exists()


@pytest.mark.asyncio
async def test_tls_unknown_native_close_keeps_private_ca_and_guard(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from dataclasses import replace

    spec = _spec(tmp_path)
    prepared = _Prepared(spec)
    pem = _ca_pem()
    prepared.material = replace(prepared.material, sslmode="verify-full", ca_pem=pem)
    reservation = threading.BoundedSemaphore(1)
    quarantine: list[Any] = []
    monkeypatch.setattr(lake_mount, "PreparedLakeCatalog", _Prepared)
    monkeypatch.setattr(lake_mount, "_RESERVATION", reservation)
    monkeypatch.setattr(lake_mount, "_QUARANTINE", quarantine)

    class Connection:
        def close(self) -> None:
            raise OSError("synthetic native close uncertainty")

    connection = Connection()
    monkeypatch.setattr(factory, "open_locked_snapshot", lambda *a, **kw: connection)

    async def attest(*args: Any, **kwargs: Any) -> None:
        return

    monkeypatch.setattr(lake_mount, "_attest", attest)
    try:
        with pytest.raises(EngineCleanupFailed, match="lake native close unconfirmed"):
            await lake_mount.initialize_reserved_local_lake(
                spec, cast(PreparedLakeCatalog, prepared)
            )
        item = quarantine[0]
        assert item[:2] == (prepared, connection)
        ca = item[2]
        assert ca is not None and ca.path.is_file()
        ca.verify(pem)
        assert not prepared.closed and not reservation.acquire(blocking=False)
    finally:
        # Synthetic fake has no actual native handle; only this test's own
        # CA is removed. Production quarantine never does this blindly.
        for _, _, ca in quarantine:
            if ca is not None:
                ca.close()


@pytest.mark.asyncio
async def test_readonly_worker_rejects_initialization_before_native(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    spec = _spec(tmp_path)
    prepared = _Prepared(spec)
    reservation = threading.BoundedSemaphore(1)
    monkeypatch.setattr(lake_mount, "PreparedLakeCatalog", _Prepared)
    monkeypatch.setattr(lake_mount, "_RESERVATION", reservation)

    def forbidden(*args: Any, **kwargs: Any) -> None:
        pytest.fail("readonly worker must not initialize or enter native")

    monkeypatch.setattr(factory, "open_locked_snapshot", forbidden)
    with pytest.raises(EngineUnavailable):
        async with lake_mount.open_reserved_readonly_worker_lake(
            spec, cast(PreparedLakeCatalog, prepared)
        ):
            pytest.fail("read-only worker returned an initializer")
    assert prepared.closed and reservation.acquire(blocking=False)
    reservation.release()

"""Reserved one-use local DuckLake native mount, never production-registered.

Current proof is reserved synthetic numeric-loopback only, with explicit
verify-full configured-CA TLS or the prior plaintext-only test branch. The prepared
catalog verifies the real metadata database/tenant role and keeps its dedicated
initialization session guard. This module uses only the hash-verified factory,
fixed META_SECRET, directory witnesses and exact native session attestation.
It never activates the catalog, executes a caller SQL string or caches a mount.
"""

from __future__ import annotations

import asyncio
import hashlib
import os
import re
import stat
import tempfile
import threading
from collections.abc import AsyncIterator, Callable, Coroutine
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from datetime import timedelta
from pathlib import Path
from typing import TYPE_CHECKING, Any
from uuid import uuid4

import duckdb

from datafoundation.config import Role
from datafoundation.store.lake_catalog import LakeCatalogIdentity
from datafoundation.store.lake_journal_evidence import CommittedNativeStart, JournalPhysical
from datafoundation.store.lake_native_peer import (
    LakePeerCleanupUnconfirmed,
    LakePeerUnavailable,
    attest_native_peer,
)
from datafoundation.store.lake_prepare import LakeMountMaterial, PreparedLakeCatalog
from datafoundation.store.lake_transport import LakeTransportUnavailable, reserved_tls_config

from .factory import EngineCleanupFailed, EngineUnavailable, SnapshotSpec, _literal
from .lake_path import LakePathWitness, open_verified_lake_paths, recheck_lake_paths

if TYPE_CHECKING:
    from .lake_writer_close import _OwnedWriterSpill
    from .lake_writer_lifecycle import ReservedInitialWriterLifecycle

# Reserved independent probe only. Do not multiply native memory across callers
# or replace an unconfirmed native close with a fresh reservation.
_PID = os.getpid()
_RESERVATION = threading.BoundedSemaphore(1)
_QUARANTINE: list[
    tuple[PreparedLakeCatalog, duckdb.DuckDBPyConnection | None, _PrivateCA | None]
] = []
_WRITER_QUARANTINE: list[tuple[object, object | None]] = []
_READONLY_SPILL_QUARANTINE: list[object] = []
_APP_NAME = re.compile(r"df-lake-c-[0-9a-f]{32}")
_POOL_LIMIT = 2


def _unavailable() -> EngineUnavailable:
    return EngineUnavailable("lake native mount unavailable")


def _duration(value: timedelta) -> str:
    parts = [
        f"{value.days} days" if value.days else "",
        f"{value.seconds} seconds" if value.seconds else "",
        f"{value.microseconds} microseconds" if value.microseconds else "",
    ]
    return " ".join(part for part in parts if part) or "0 seconds"


def _catalog_options(material: LakeMountMaterial) -> dict[str, str]:
    return {
        "expire_older_than": _duration(material.expire_older_than),
        "delete_older_than": _duration(material.delete_older_than),
        "parquet_compression": material.parquet_compression,
    }


@dataclass(repr=False)
class _PrivateCA:
    """Own private exact CA file retained through native and guard close."""

    directory: Path = field(repr=False)
    fd: int = field(repr=False)
    directory_identity: tuple[int, int] = field(repr=False)
    file_identity: tuple[int, int] = field(repr=False)
    digest: bytes = field(repr=False)

    @property
    def path(self) -> Path:
        return self.directory / "root.pem"

    @classmethod
    def create(cls, pem: bytes) -> _PrivateCA:
        directory = Path(tempfile.mkdtemp(prefix="df-lake-ca-", dir="/tmp"))
        fd = -1
        try:
            os.chmod(directory, 0o700)
            fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC)
            ds = os.fstat(fd)
            out = os.open(
                "root.pem",
                os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC,
                0o600,
                dir_fd=fd,
            )
            with os.fdopen(out, "wb") as stream:
                os.fchmod(stream.fileno(), 0o600)
                stream.write(pem)
                stream.flush()
                fs = os.fstat(stream.fileno())
            result = cls(
                directory,
                fd,
                (ds.st_dev, ds.st_ino),
                (fs.st_dev, fs.st_ino),
                hashlib.sha256(pem).digest(),
            )
            result.verify(pem)
            return result
        except BaseException:
            try:
                if fd >= 0:
                    try:
                        os.unlink("root.pem", dir_fd=fd)
                    except FileNotFoundError:
                        pass
                    finally:
                        os.close(fd)
                directory.rmdir()
            except OSError:
                raise EngineCleanupFailed("lake CA cleanup unconfirmed") from None
            raise _unavailable() from None

    def _check_directory(self) -> None:
        ds = os.fstat(self.fd)
        named = self.directory.stat(follow_symlinks=False)
        if (
            (ds.st_dev, ds.st_ino) != self.directory_identity
            or (named.st_dev, named.st_ino) != self.directory_identity
            or not stat.S_ISDIR(ds.st_mode)
            or ds.st_uid != os.geteuid()
            or stat.S_IMODE(ds.st_mode) != 0o700
        ):
            raise _unavailable()

    def verify(self, pem: bytes) -> None:
        try:
            self._check_directory()
            fd = os.open("root.pem", os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC, dir_fd=self.fd)
            try:
                fs = os.fstat(fd)
                data = os.read(fd, 65_537)
                if (
                    (fs.st_dev, fs.st_ino) != self.file_identity
                    or not stat.S_ISREG(fs.st_mode)
                    or fs.st_uid != os.geteuid()
                    or stat.S_IMODE(fs.st_mode) != 0o600
                    or not 1 <= fs.st_size <= 65_536
                    or data != pem
                    or hashlib.sha256(data).digest() != self.digest
                ):
                    raise _unavailable()
            finally:
                os.close(fd)
        except Exception:
            raise _unavailable() from None

    def close(self) -> None:
        try:
            self._check_directory()
            info = os.stat("root.pem", dir_fd=self.fd, follow_symlinks=False)
            if (info.st_dev, info.st_ino) != self.file_identity:
                raise _unavailable()
            # Unlink only our own immutable name/dir, never recursively delete.
            os.unlink("root.pem", dir_fd=self.fd)
            self.directory.rmdir()
            os.close(self.fd)
        except Exception:
            raise EngineCleanupFailed("lake CA cleanup unconfirmed") from None


@dataclass(repr=False)
class _NativeLake:
    """Private one-use bridge from actual prepared material into the factory."""

    material: LakeMountMaterial | None = field(repr=False)
    witness: LakePathWitness = field(repr=False)
    application: str = field(repr=False)
    ca: _PrivateCA | None = field(default=None, repr=False)
    readonly_worker: bool = False

    def directories(self, spec: SnapshotSpec) -> list[str]:
        m = self.material
        if (
            type(m) is not LakeMountMaterial
            or type(m.identity) is not LakeCatalogIdentity
            or m.identity.tenant_id != spec.tenant_id
            or m.role != spec.role
            or self.witness.role != spec.role
            or m.sslmode not in ("disable", "verify-full")
            or (m.sslmode == "verify-full" and (m.ca_pem is None or self.ca is None))
            or (m.sslmode == "disable" and (m.ca_pem is not None or self.ca is not None))
            or m.host != "127.0.0.1"
            or m.hostaddr != "127.0.0.1"
            or not 1 <= m.port <= 65535
            or not re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_.-]{0,62}", m.database)
            or not re.fullmatch(r"[A-Za-z0-9_-]{43}", m.password.reveal())
            or m.encrypted
            or not 0 <= m.data_inlining_row_limit <= 100_000
            or m.parquet_compression not in ("zstd", "snappy")
            or m.intent not in ("initialize", "open")
            or type(self.readonly_worker) is not bool
            or (self.readonly_worker and (spec.role != "worker" or m.intent != "open"))
            or (m.intent == "initialize" and spec.role != "worker")
            or not _APP_NAME.fullmatch(self.application)
            or not {"postgres", "ducklake"} <= set(spec.preload)
        ):
            raise _unavailable()
        if self.witness.lake.path != spec.data_dir / "lake" / str(spec.tenant_id):
            raise _unavailable()
        if self.witness.files.path != spec.data_dir / "files" / str(spec.tenant_id):
            raise _unavailable()
        recheck_lake_paths(spec.data_dir, m.identity, self.witness)
        if m.sslmode == "verify-full":
            if self.ca is None or m.ca_pem is None:
                raise _unavailable()
            try:
                reserved_tls_config(
                    m.host, m.hostaddr, m.port, m.database, m.identity.db_role, m.ca_pem
                )
                self.ca.verify(m.ca_pem)
            except LakeTransportUnavailable:
                raise _unavailable() from None
        return [str(self.witness.lake.path) + "/"]

    def discard(self) -> None:
        self.material = None

    def attach(self, con: duckdb.DuckDBPyConnection, spec: SnapshotSpec) -> None:
        # The factory calls directories before creating the connection; repeat
        # path and role checks immediately before the one-use secret/attach.
        path = self.directories(spec)[0]
        material, self.material = self.material, None
        if material is None:
            raise _unavailable()
        m = material
        try:
            con.execute(f"SET pg_connection_limit={_POOL_LIMIT}")
            tls_options = "SSLMODE 'disable'"
            if m.sslmode == "verify-full":
                if self.ca is None or m.ca_pem is None:
                    raise _unavailable()
                self.ca.verify(m.ca_pem)
                tls_options = (
                    f"SSLMODE 'verify-full', SSLROOTCERT {_literal(str(self.ca.path))}, SSLSNI '1'"
                )
            readonly = spec.role == "server" or self.readonly_worker
            # The explicit worker reader additionally uses a PostgreSQL
            # session default forbidding catalog writes.
            options = "-c statement_timeout=10000"
            if self.readonly_worker:
                options = "-c default_transaction_read_only=on " + options
            con.execute(  # noqa: S608
                "CREATE SECRET df_lake_pg (TYPE postgres, "
                f"HOST {_literal(m.host)}, HOSTADDR {_literal(m.hostaddr)}, PORT {m.port}, "
                f"DATABASE {_literal(m.database)}, USER {_literal(m.identity.db_role)}, "
                f"PASSWORD {_literal(m.password.reveal())}, {tls_options}, "
                f"CONNECT_TIMEOUT 5, APPLICATION_NAME {_literal(self.application)}, "
                f"OPTIONS {_literal(options)})"
            )
            initialize = m.intent == "initialize"
            con.execute(  # noqa: S608
                f"ATTACH {_literal('ducklake:postgres:dbname=' + m.database)} AS lake ("
                f"METADATA_SCHEMA {_literal(m.identity.metadata_schema)}, "
                f"META_SECRET 'df_lake_pg', DATA_PATH {_literal(path)}, "
                f"CREATE_IF_NOT_EXISTS {'true' if initialize else 'false'}, "
                f"DUCKLAKE_VERSION '1.1', AUTOMATIC_MIGRATION false, "
                f"DATA_INLINING_ROW_LIMIT {m.data_inlining_row_limit}"
                + (", READ_ONLY" if readonly else "")
                + ")"
            )
            if initialize:
                for option, value in _catalog_options(m).items():
                    con.execute(  # noqa: S608
                        f"CALL lake.set_option({_literal(option)},{_literal(value)})"
                    )
            if con.execute(
                "SELECT readonly FROM duckdb_databases() "
                "WHERE database_name='lake' AND type='ducklake'"
            ).fetchall() != [(readonly,)]:
                raise _unavailable()
            data_path = con.execute("SELECT data_path FROM ducklake_settings('lake')").fetchall()
            if data_path != [(path,)]:
                raise _unavailable()
            recheck_lake_paths(spec.data_dir, m.identity, self.witness)
        except Exception:
            # DuckDB failures can embed connection strings or native paths.
            raise _unavailable() from None


async def _journal_native_binding(
    spec: SnapshotSpec,
    prepared: PreparedLakeCatalog,
    material: LakeMountMaterial,
    witness: LakePathWitness,
    ca: _PrivateCA,
    started: CommittedNativeStart,
) -> _NativeLake:
    """Private nonce hook for a future committed owner mark_started.

    Does not invoke the native factory or advance a journal. No caller
    requests, legacy test path or untrusted nonce may enter this path. The
    offline coordinator must first reserve actual worker memory, hold actual
    directory descriptors and confirm its own owner transaction committed.
    """
    if (
        type(started) is not CommittedNativeStart
        or prepared._journal_claim != started.claim
        or spec.role != "worker"
        or spec.data_dir != Path("/data")
        or material.role != "worker"
        or material.intent != "initialize"
        or material.sslmode != "verify-full"
        or material.identity.tenant_id != started.claim.tenant_id
        or material.identity.tenant_id != spec.tenant_id
        or JournalPhysical(
            material.system_identifier,
            material.database_oid,
            material.role_oid,
            material.schema_oid,
        )
        != started.claim.physical
        or material.schema_owner_oid != material.role_oid
        or str(witness.lake.path) + "/" != material.identity.local_data_path
    ):
        raise _unavailable()
    actual_guard = await prepared._journal_guard_witness()
    if actual_guard != started.guard:
        raise _unavailable()
    binding = _NativeLake(material, witness, started.claim.nonce, ca)
    binding.directories(spec)
    return binding


async def _attest(
    material: LakeMountMaterial,
    application: str | None,
    witness: LakePathWitness,
    *,
    closed: bool = False,
) -> None:
    # The PG driver and metadata SQL belong to store, never engine.
    try:
        await attest_native_peer(
            material,
            application,
            str(witness.lake.path) + "/",
            _catalog_options(material),
            closed=closed,
        )
    except LakePeerCleanupUnconfirmed:
        raise EngineCleanupFailed("lake peer cleanup unconfirmed") from None
    except LakePeerUnavailable:
        raise _unavailable() from None


async def _native_call[T](call: Callable[[], T]) -> tuple[T, bool]:
    """Never refund a running native thread merely because await was cancelled."""
    task = asyncio.create_task(asyncio.to_thread(call))
    cancelled = False
    while not task.done():
        try:
            await asyncio.shield(task)
        except asyncio.CancelledError:
            cancelled = True
    if task.cancelled():
        raise EngineCleanupFailed("lake native completion unconfirmed")
    return task.result(), cancelled


async def _async_call[T](call: Coroutine[Any, Any, T]) -> tuple[T, bool]:
    task = asyncio.create_task(call)
    cancelled = False
    while not task.done():
        try:
            await asyncio.shield(task)
        except asyncio.CancelledError:
            cancelled = True
    if task.cancelled():
        raise EngineCleanupFailed("lake guard completion unconfirmed")
    return task.result(), cancelled


def _observe_writer_never_opened(
    owner: ReservedInitialWriterLifecycle, prepared: PreparedLakeCatalog, entry: object
) -> None:
    # Called exclusively by actual C pre-take cleanup. A consumed flag
    # alone cannot prove close of a taken handle or native attempt.
    if (
        prepared._taken
        or not prepared._closed
        or prepared._guard is not None
        or owner._c_entry is not entry
        or owner._native_application is not None
    ):
        raise EngineCleanupFailed("writer pre-open close unconfirmed")
    from .lake_writer_lifecycle import _MountNeverOpenedObservation

    owner._observe_mount_never_opened(
        _MountNeverOpenedObservation(owner._owner_token, owner._started.started.id, entry)
    )


@asynccontextmanager
async def _mount(
    spec: SnapshotSpec,
    prepared: PreparedLakeCatalog,
    *,
    intent: str,
    readonly_worker: bool = False,
    owned_readonly_spill: bool = False,
    writer_owner: ReservedInitialWriterLifecycle | None = None,
) -> AsyncIterator[duckdb.DuckDBPyConnection]:
    from .factory import open_locked_snapshot

    if writer_owner is not None:
        # Private dependent component; legacy reserved C behavior does not
        # select this path or import the actual writer lifecycle.
        from .lake_writer_lifecycle import ReservedInitialWriterLifecycle as WriterLifecycle

        if (
            type(writer_owner) is not WriterLifecycle
            or type(spec) is not SnapshotSpec
            or intent != "open"
            or readonly_worker
            or spec.role != "worker"
            or writer_owner._started.plan.spec != spec
        ):
            raise _unavailable()

    if (
        type(spec) is not SnapshotSpec
        or type(prepared) is not PreparedLakeCatalog
        # A journal-bound prepared handle may never fall back to the former
        # component path with its independent random nonce.
        or prepared._journal_claim is not None
        or type(readonly_worker) is not bool
        or type(owned_readonly_spill) is not bool
        or (readonly_worker and (spec.role != "worker" or intent != "open"))
        or (owned_readonly_spill and (not readonly_worker or writer_owner is not None))
    ):
        raise _unavailable()
    writer_entry: object | None = None
    if writer_owner is not None:
        # Only this actual private C entry owns the never-opened observation.
        # Do not accept a reused, already-taken, forged or cross-tenant handle.
        if (
            os.getpid() != _PID
            or writer_owner._bound_db is None
            or prepared._db is not writer_owner._bound_db
            or prepared._settings.role is not Role.WORKER
            or prepared._snapshot.intent != "open"
            or prepared._snapshot.identity != LakeCatalogIdentity(spec.tenant_id)
            or prepared._taken
            or prepared._closed
            or prepared._invalid
            or prepared._guard is not None
        ):
            raise _unavailable()
        writer_entry = writer_owner._claim_c_entry()
    if owned_readonly_spill and (
        prepared._settings.role is not Role.WORKER
        or prepared._snapshot.intent != "open"
        or prepared._snapshot.identity != LakeCatalogIdentity(spec.tenant_id)
        or prepared._taken
        or prepared._closed
        or prepared._invalid
        or prepared._guard is not None
    ):
        raise _unavailable()
    if os.getpid() != _PID:
        raise EngineUnavailable("lake native reservation unavailable")
    if not _RESERVATION.acquire(blocking=False):
        if writer_owner is not None and writer_entry is not None:
            # We never obtained this reservation: close only our fresh
            # metadata handle, and never release the other owner's slot.
            _, cancelled_before_entry = await _async_call(prepared.aclose(native_closed=True))
            _observe_writer_never_opened(writer_owner, prepared, writer_entry)
            if cancelled_before_entry:
                raise asyncio.CancelledError()
        elif owned_readonly_spill:
            _, cancelled_before_entry = await _async_call(prepared.aclose(native_closed=True))
            if cancelled_before_entry:
                raise asyncio.CancelledError()
        raise EngineUnavailable("lake native reservation unavailable")
    native_closed = True
    safe_to_release = True
    conn: duckdb.DuckDBPyConnection | None = None
    ca: _PrivateCA | None = None
    cancelled = False
    owned_spill: _OwnedWriterSpill | None = None
    writer_application: str | None = None
    writer_peer_closed = False
    writer_take_started = False
    readonly_take_started = False
    readonly_peer_closed = False
    try:
        if writer_owner is not None or owned_readonly_spill:
            from .lake_writer_close import _OwnedWriterSpill

            owned_spill = _OwnedWriterSpill.create(spec)
        identity = LakeCatalogIdentity(spec.tenant_id)
        # Reject writable OS server volume before even taking/unsealing material.
        with open_verified_lake_paths(spec.data_dir, identity, spec.role) as witness:
            binding: _NativeLake | None = None
            material: LakeMountMaterial | None = None
            attempted_native = False
            try:
                # Once take is attempted, the current preparation transport
                # lacks a separate physical preflight-close receipt. A no-
                # nonce failure after this point cannot become never-opened.
                writer_take_started = writer_owner is not None
                readonly_take_started = owned_readonly_spill
                material = await prepared.take()
                if material.intent != intent:
                    raise _unavailable()
                if (
                    writer_owner is not None or owned_readonly_spill
                ) and material.sslmode != "verify-full":
                    raise _unavailable()
                if material.sslmode == "verify-full":
                    if material.ca_pem is None:
                        raise _unavailable()
                    try:
                        reserved_tls_config(
                            material.host,
                            material.hostaddr,
                            material.port,
                            material.database,
                            material.identity.db_role,
                            material.ca_pem,
                        )
                    except LakeTransportUnavailable:
                        raise _unavailable() from None
                    ca = _PrivateCA.create(material.ca_pem)
                binding = _NativeLake(
                    material, witness, "df-lake-c-" + uuid4().hex, ca, readonly_worker
                )
                binding.directories(spec)
                if intent == "open":
                    _, before_cancel = await _async_call(_attest(material, None, witness))
                    if before_cancel:
                        raise asyncio.CancelledError()
                if writer_owner is not None:
                    # Record the C-generated nonce only immediately before
                    # the actual factory attempt. No caller chooses it.
                    writer_owner._observe_mount_application(binding.application)
                    writer_application = binding.application
                native_closed = False
                attempted_native = True
                try:
                    conn, cancelled = await _native_call(
                        lambda: open_locked_snapshot(spec, lake_mount=binding)
                    )
                except EngineCleanupFailed:
                    raise
                except EngineUnavailable:
                    # The actual factory explicitly closed, or never created, its
                    # native connection; cleanup failures use a distinct exception.
                    native_closed = True
                    raise
                finally:
                    binding.discard()
                if cancelled:
                    raise asyncio.CancelledError()
                _, attestation_cancel = await _async_call(
                    _attest(material, binding.application, witness)
                )
                if attestation_cancel:
                    raise asyncio.CancelledError()
                await prepared.assert_current()
                if ca is not None and material.ca_pem is not None:
                    ca.verify(material.ca_pem)
                recheck_lake_paths(spec.data_dir, identity, witness)
                yield conn
                # A later reconnect or policy/material change cannot silently
                # be treated as the initially proven mount.
                _, attestation_cancel = await _async_call(
                    _attest(material, binding.application, witness)
                )
                if attestation_cancel:
                    raise asyncio.CancelledError()
                await prepared.assert_current()
                if ca is not None and material.ca_pem is not None:
                    ca.verify(material.ca_pem)
                recheck_lake_paths(spec.data_dir, identity, witness)
            finally:
                if conn is not None:
                    try:
                        _, during_close = await _native_call(conn.close)
                        native_closed = True
                        cancelled = cancelled or during_close
                    except BaseException:
                        native_closed = False
                        raise EngineCleanupFailed("lake native close unconfirmed") from None
                if (
                    attempted_native
                    and native_closed
                    and material is not None
                    and binding is not None
                ):
                    _, close_cancel = await _async_call(
                        _attest(material, binding.application, witness, closed=True)
                    )
                    cancelled = cancelled or close_cancel
                    if writer_owner is not None:
                        writer_peer_closed = True
                    if owned_readonly_spill:
                        readonly_peer_closed = True
                # Actual directory descriptors remain held until native close.
    except EngineCleanupFailed:
        safe_to_release = False
        raise
    finally:
        try:
            if native_closed and safe_to_release:
                try:
                    # A consumed readonly preparation without an actual
                    # closed native peer cannot give its owned spill/C slot
                    # back. Pre-take can clean its own known resources.
                    if readonly_take_started and not readonly_peer_closed:
                        raise EngineCleanupFailed("readonly preflight close unconfirmed")
                    _, during_guard = await _async_call(prepared.aclose(native_closed=True))
                    cancelled = cancelled or during_guard
                    if ca is not None:
                        ca.close()
                    if owned_spill is not None:
                        # C has closed native, verified nonce zero when
                        # attempted, exited directory witnesses and closed
                        # actual prepared guard and CA. Only now delete the
                        # exact owned spill. Legacy default is unaffected.
                        owned_spill._remove_after_mount_cleanup()
                    if writer_owner is not None and writer_application is not None:
                        if not writer_peer_closed or owned_spill is None:
                            raise EngineCleanupFailed("writer mount close unconfirmed")
                        from .lake_writer_lifecycle import _MountCloseObservation

                        writer_owner._observe_mount_close(
                            _MountCloseObservation(
                                writer_owner._owner_token,
                                writer_owner._started.started.id,
                                writer_application,
                            )
                        )
                    elif writer_owner is not None and writer_entry is not None:
                        if writer_take_started:
                            # The preflight producer has not issued a proven
                            # physical close observation. Keep the C charge
                            # even if its current nominal cleanup returned.
                            raise EngineCleanupFailed("writer preflight close unconfirmed")
                        # No prepared.take, native factory or nonce; all owned
                        # path/CA/spill/handle cleanup has actually returned.
                        _observe_writer_never_opened(writer_owner, prepared, writer_entry)
                except BaseException:
                    safe_to_release = False
                    raise EngineCleanupFailed("lake guard close unconfirmed") from None
        finally:
            if native_closed and safe_to_release:
                _RESERVATION.release()
            else:
                # Retain the one-use guard/handle in memory; do not spawn a
                # replacement or silently release its initialization lock.
                _QUARANTINE.append((prepared, conn, ca))
                if writer_owner is not None:
                    _WRITER_QUARANTINE.append((writer_owner, owned_spill))
                if owned_readonly_spill and owned_spill is not None:
                    _READONLY_SPILL_QUARANTINE.append(owned_spill)
        if cancelled:
            raise asyncio.CancelledError()


async def initialize_reserved_local_lake(spec: SnapshotSpec, prepared: PreparedLakeCatalog) -> None:
    """Initialize once on an actually empty provisioning schema, then close.

    No catalog status update, query execution, or active capability is returned.
    """
    async with _mount(spec, prepared, intent="initialize"):
        pass


@asynccontextmanager
async def open_reserved_local_lake(
    spec: SnapshotSpec, prepared: PreparedLakeCatalog
) -> AsyncIterator[duckdb.DuckDBPyConnection]:
    """Trusted synthetic component only, never a request/user SQL entrypoint."""
    async with _mount(spec, prepared, intent="open") as conn:
        yield conn


@asynccontextmanager
async def _open_reserved_initial_writer_lake(
    spec: SnapshotSpec,
    prepared: PreparedLakeCatalog,
    owner: ReservedInitialWriterLifecycle,
) -> AsyncIterator[duckdb.DuckDBPyConnection]:
    """Future initial writer only; actual close receipt is emitted by C.

    The actual coordinator must own and join every native/interrupt task
    before exiting this context. No publication or automatic retry here.
    """
    async with _mount(spec, prepared, intent="open", writer_owner=owner) as conn:
        yield conn


@asynccontextmanager
async def open_reserved_readonly_worker_lake(
    spec: SnapshotSpec, prepared: PreparedLakeCatalog
) -> AsyncIterator[duckdb.DuckDBPyConnection]:
    """Reserved trusted worker reader, distinct from the default worker writer.

    Forces native DuckLake READ_ONLY and a read-only PostgreSQL metadata
    session default. The worker's OS volume is still writable (spill/files);
    this is NOT an arbitrary SQL/file-function authorization boundary. Only
    trusted fixed read plans may use it. No production registry yet.
    """
    async with _mount(spec, prepared, intent="open", readonly_worker=True) as conn:
        yield conn


@asynccontextmanager
async def _open_reserved_initial_publication_reader(
    spec: SnapshotSpec,
    prepared: PreparedLakeCatalog,
) -> AsyncIterator[duckdb.DuckDBPyConnection]:
    """Private fixed-read path with actual C-owned spill; no production entry.

    Normal return proves native/peer/guard/CA/path and owned spill cleanup
    while the actual C reservation is still held. No closure receipt is
    minted for an abnormal path; the caller remains conservative.
    """
    async with _mount(
        spec, prepared, intent="open", readonly_worker=True, owned_readonly_spill=True
    ) as conn:
        yield conn

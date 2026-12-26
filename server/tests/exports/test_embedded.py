"""True server-cache budget and native slot ownership for embedded exports."""

from __future__ import annotations

import threading
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

import pytest

from datafoundation.engine.async_query import AsyncSnapshotEngine
from datafoundation.engine.cache import CacheLimits, EngineBusy, InstanceCache
from datafoundation.engine.factory import EngineUnavailable, SnapshotSpec
from datafoundation.engine.query import QueryCanceled, QueryTimeout
from datafoundation.engine.runtime import ServerSnapshotRuntime
from datafoundation.gateway.exports import embedded
from datafoundation.gateway.exports.execution import _write_cursor
from datafoundation.gateway.exports.files import discard_artifact, open_artifact
from datafoundation.gateway.rewrite import rewrite
from datafoundation.policy.decision import PolicyPrincipal

A, B = UUID(int=1), UUID(int=2)


def _runtime(root: Path) -> ServerSnapshotRuntime:
    ext = root / "extensions"
    ext.mkdir()
    for tenant in (A, B):
        (root / "files" / str(tenant)).mkdir(parents=True)
    cache = InstanceCache(
        CacheLimits(512, busy_seconds=0.15, scan_seconds=0.02, drain_seconds=0.05)
    )
    runtime = ServerSnapshotRuntime(root, ext, cache, AsyncSnapshotEngine(cache))
    for tenant in (A, B):
        cache.activate(SnapshotSpec(root, ext, tenant), 1)
    return runtime


def _plan(tenant: UUID, sql: str, max_rows: int = 1_000_000) -> Any:
    return rewrite(
        sql,
        {},
        PolicyPrincipal(tenant, "member", "sql", uuid4()),
        (),
        datetime.now(UTC),
        purpose="export",
        max_rows=max_rows,
    )


@pytest.mark.security
@pytest.mark.req("08:S-09")
def test_embedded_native_stream_uses_existing_instance_and_no_spill(tmp_path: Path) -> None:
    runtime = _runtime(tmp_path)
    try:
        with runtime.cache.acquire(A, 1) as lease:
            lease.cursor.execute("CREATE TABLE shared(id INT); INSERT INTO shared VALUES(7)")
        assert runtime.cache.live_instances == 1 and runtime.cache.live_memory_mib == 512
        plan = _plan(A, "SELECT n FROM range(22001) t(n)", 20001)
        result = embedded.stream_embedded_export(runtime, A, 1, plan, format="xlsx")
        assert result.rows == 20001 and result.truncated_by == "rows"
        with open_artifact(tmp_path, A, result.relative, result.bytes, result.sha256) as stream:
            assert stream.read(2) == b"PK"
        discard_artifact(tmp_path, A, result)
        assert runtime.cache.live_instances == 1 and runtime.cache.live_memory_mib == 512
        assert not (tmp_path / "tmp").exists()
        with runtime.cache.acquire(A, 1) as lease:
            assert lease.cursor.execute("SELECT id FROM shared").fetchone() == (7,)
        costly = _plan(
            A, "SELECT sum(a.n+b.n) FROM range(100000) a(n) CROSS JOIN range(100000) b(n)"
        )
        with pytest.raises(QueryTimeout):
            embedded.stream_embedded_export(runtime, A, 1, costly, timeout_s=0.1)
        assert not list(tmp_path.glob("incoming/*/exports/*"))
    finally:
        assert runtime.close()


@pytest.mark.security
@pytest.mark.req("08:S-09")
@pytest.mark.parametrize("retire", [False, True])
def test_embedded_native_lease_never_refunds_before_actual_exit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, retire: bool
) -> None:
    runtime = _runtime(tmp_path)
    start, release, signal = threading.Event(), threading.Event(), threading.Event()
    original = _write_cursor

    def pause(*args: Any, **kwargs: Any) -> Any:
        cursor = args[0]
        assert cursor.execute("SELECT 42").fetchone() == (42,)
        start.set()
        assert release.wait(3)
        return original(*args, **kwargs)

    monkeypatch.setattr(embedded, "_write_cursor", pause)
    plan = _plan(A, "SELECT 1")
    try:
        with ThreadPoolExecutor(max_workers=1) as pool:
            future = pool.submit(
                embedded.stream_embedded_export, runtime, A, 1, plan, cancel=signal
            )
            try:
                assert start.wait(3)
                assert runtime.cache.live_memory_mib == 512 and runtime.cache.live_leases == 1
                if retire:
                    runtime.cache.activate(SnapshotSpec(tmp_path, runtime.extension_dir, A), 2)
                    with pytest.raises(EngineBusy):
                        runtime.cache.acquire(A, 2)
                else:
                    signal.set()
                    with pytest.raises(EngineBusy):
                        runtime.cache.acquire(B, 1)
                assert not future.done() and runtime.cache.live_memory_mib == 512
            finally:
                release.set()
            with pytest.raises(EngineUnavailable if retire else QueryCanceled):
                future.result(timeout=5)
        assert not list(tmp_path.glob("incoming/*/exports/*"))
        with runtime.cache.acquire(A, 2) if retire else runtime.cache.acquire(B, 1):
            assert runtime.cache.live_memory_mib == 512
    finally:
        release.set()
        assert runtime.close()


@pytest.mark.security
@pytest.mark.req("15:V-27")
def test_embedded_format_errors_and_native_cleanup_fail_closed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import duckdb

    from datafoundation.engine.query import QueryResourceExceeded, QueryRuntimeError

    runtime = _runtime(tmp_path)
    try:
        plan = _plan(A, "SELECT 1")
        with pytest.raises(EngineUnavailable):
            embedded.stream_embedded_export(runtime, A, -1, plan)
        signal = threading.Event()
        signal.set()
        with pytest.raises(QueryCanceled):
            embedded.stream_embedded_export(runtime, A, 1, plan, cancel=signal)
        oversized = _plan(A, f"SELECT '{'x' * 32768}' AS text")  # noqa: S608
        with pytest.raises(QueryResourceExceeded):
            embedded.stream_embedded_export(runtime, A, 1, oversized, format="xlsx")
        invalid = _plan(A, "SELECT '\x01' AS text")
        with pytest.raises(QueryRuntimeError):
            embedded.stream_embedded_export(runtime, A, 1, invalid, format="xlsx")

        def denied(*args: Any, **kwargs: Any) -> Any:
            raise duckdb.PermissionException("synthetic native exception")

        monkeypatch.setattr(embedded, "_write_cursor", denied)
        with pytest.raises(EngineUnavailable, match="embedded export failed"):
            embedded.stream_embedded_export(runtime, A, 1, plan)
        assert not list(tmp_path.glob("incoming/*/exports/*"))
    finally:
        assert runtime.close()


@pytest.mark.security
@pytest.mark.req("15:V-27")
def test_embedded_artifact_discard_if_cleanup_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    runtime = _runtime(tmp_path)
    try:

        def fail(*args: Any) -> None:
            raise RuntimeError("synthetic cleanup failure")

        monkeypatch.setattr(embedded, "cleanup_file_views", fail)
        with pytest.raises(EngineUnavailable):
            embedded.stream_embedded_export(runtime, A, 1, _plan(A, "SELECT 1"))
        assert not list(tmp_path.glob("incoming/*/exports/*"))
    finally:
        assert runtime.close()

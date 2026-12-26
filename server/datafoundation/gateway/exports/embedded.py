"""Embedded CSV/XLSX stream on the existing server instance budget, not a worker."""

from __future__ import annotations

import math
import threading
import time
from typing import Literal
from uuid import UUID

import duckdb

from datafoundation.engine.cache import EngineBusy
from datafoundation.engine.factory import EngineUnavailable
from datafoundation.engine.file_views import (
    FileBinding,
    check_bindings,
    cleanup_file_views,
    install_file_views,
)
from datafoundation.engine.query import (
    QueryCanceled,
    QueryResourceExceeded,
    QueryRuntimeError,
    QueryTimeout,
)
from datafoundation.engine.query_io import TemporaryVisible, cleanup_visible, install_visible
from datafoundation.engine.runtime import ServerSnapshotRuntime
from datafoundation.gateway.rewrite import Rewritten

from .execution import _write_cursor
from .files import MAX_BYTES, MAX_ROWS, Artifact, ExportFileError, discard_artifact


def stream_embedded_export(
    runtime: ServerSnapshotRuntime,
    tenant: UUID,
    generation: int,
    plan: Rewritten,
    *,
    files: tuple[FileBinding, ...] = (),
    cancel: threading.Event | None = None,
    timeout_s: float = 300,
    max_bytes: int = MAX_BYTES,
    format: Literal["csv", "xlsx"] = "csv",
) -> Artifact:
    """Synchronous job-owned work; original cache owns native budget/leases.

    No separate DuckDB instance, no spill directory, no input SQL. Caller
    must retain the job's own slot until native cursor release actually returns.
    """
    if (
        not isinstance(runtime, ServerSnapshotRuntime)
        or not isinstance(tenant, UUID)
        or type(generation) is not int
        or generation < 0
        or type(plan.max_rows) is not int
        or not 1 <= plan.max_rows <= MAX_ROWS
        or not math.isfinite(timeout_s)
        or not 0 < timeout_s <= 300
        or format not in {"csv", "xlsx"}
    ):
        raise EngineUnavailable("invalid embedded export execution")
    deadline = time.monotonic() + timeout_s
    stop = threading.Event()
    artifact: Artifact | None = None

    def check() -> None:
        if cancel is not None and cancel.is_set():
            raise QueryCanceled("query canceled")
        if time.monotonic() >= deadline:
            raise QueryTimeout("query timed out")

    try:
        check()
        check_bindings(tenant, files)
        with runtime.cache.acquire(tenant, generation) as lease:
            cursor = lease.cursor

            def aborted() -> bool:
                return (
                    (cancel is not None and cancel.is_set())
                    or time.monotonic() >= deadline
                    or lease.interrupted.is_set()
                )

            def check_lease() -> None:
                check()
                if lease.interrupted.is_set():
                    raise EngineUnavailable("engine generation interrupted")

            def interrupt() -> None:
                while not stop.wait(0.01):
                    if aborted():
                        lease.interrupt()

            controller = threading.Thread(
                target=interrupt, name="df-embedded-export-interrupt", daemon=True
            )
            started = False
            visible_tables: list[str] = []
            file_views: list[str] = []
            try:
                controller.start()
                started = True
                check_lease()
                install_visible(
                    cursor,
                    tuple(TemporaryVisible(v.name, v.keys) for v in plan.visible_relations),
                    visible_tables,
                    aborted,
                )
                install_file_views(cursor, tenant, files, file_views, aborted)
                check_lease()
                artifact = _write_cursor(
                    cursor, runtime.data_dir, tenant, plan, check_lease, max_bytes, format
                )
                check_lease()
                if artifact.truncated:
                    cursor.interrupt()
                check_bindings(tenant, files)
                check_lease()
            except duckdb.PermissionException:
                lease.mark_bad()
                raise
            finally:
                stop.set()
                if started:
                    controller.join()
                try:
                    cleanup_file_views(cursor, file_views)
                    cleanup_visible(cursor, visible_tables)
                except Exception:
                    lease.mark_bad()
                    raise
        check()
        if artifact is None:
            raise EngineUnavailable("embedded export result unavailable")
        return artifact
    except BaseException as exc:
        if artifact is not None:
            discard_artifact(runtime.data_dir, tenant, artifact)
        if isinstance(
            exc, (KeyboardInterrupt, SystemExit, QueryCanceled, QueryTimeout, EngineBusy)
        ):
            raise
        check()
        if isinstance(exc, ExportFileError):
            if "bound" in str(exc) or "limit" in str(exc):
                raise QueryResourceExceeded("export format or resource limit") from None
            raise QueryRuntimeError("export file invalid") from None
        if isinstance(exc, duckdb.OutOfMemoryException):
            raise QueryResourceExceeded("export memory limit exceeded") from None
        raise EngineUnavailable("embedded export failed") from None

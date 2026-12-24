"""Worker-only streaming CSV execution on a locked dedicated DuckDB cursor.

This synchronous function must remain inside an owned job execution slot until
it returns (including native interrupt/close). It is not registered in the
scheduler and cannot run app/user SQL directly. No in-memory row accumulation.
"""

from __future__ import annotations

import math
import threading
import time
from collections.abc import Iterator
from uuid import UUID

import duckdb

from datafoundation.engine.factory import EngineUnavailable, SnapshotSpec
from datafoundation.engine.file_views import (
    FileBinding,
    check_bindings,
    cleanup_file_views,
    install_file_views,
)
from datafoundation.engine.query import QueryCanceled, QueryTimeout
from datafoundation.engine.query_io import (
    TemporaryVisible,
    cleanup_visible,
    encode_cell,
    install_visible,
)
from datafoundation.engine.worker import worker_snapshot
from datafoundation.gateway.rewrite import Rewritten

from .files import MAX_BYTES, MAX_ROWS, Artifact, discard_artifact, write_csv


def stream_worker_csv(
    spec: SnapshotSpec,
    tenant: UUID,
    plan: Rewritten,
    *,
    files: tuple[FileBinding, ...] = (),
    cancel: threading.Event | None = None,
    timeout_s: float = 300,
    max_bytes: int = MAX_BYTES,
) -> Artifact:
    if (
        spec.role != "worker"
        or spec.tenant_id != tenant
        or not isinstance(tenant, UUID)
        or type(plan.max_rows) is not int
        or not 1 <= plan.max_rows <= MAX_ROWS
        or not math.isfinite(timeout_s)
        or not 0 < timeout_s <= 300
    ):
        raise EngineUnavailable("invalid export execution")
    started = time.monotonic()
    deadline = started + timeout_s
    stop = threading.Event()
    artifact: Artifact | None = None

    def check() -> None:
        if cancel is not None and cancel.is_set():
            raise QueryCanceled("query canceled")
        if time.monotonic() >= deadline:
            raise QueryTimeout("query timed out")

    def aborted() -> bool:
        return (cancel is not None and cancel.is_set()) or time.monotonic() >= deadline

    try:
        check()
        check_bindings(tenant, files)
        with worker_snapshot(spec) as con:
            cursor = con.cursor()

            def interrupt() -> None:
                while not stop.wait(0.01):
                    if aborted():
                        try:
                            cursor.interrupt()
                        except Exception:  # noqa: S112
                            # A native close/interrupt race is bounded by the
                            # synchronous caller retaining the worker slot.
                            continue

            controller = threading.Thread(target=interrupt, name="df-export-interrupt", daemon=True)
            created: list[str] = []
            file_views: list[str] = []
            controller_started = False
            try:
                controller.start()
                controller_started = True
                check()
                visible = tuple(TemporaryVisible(v.name, v.keys) for v in plan.visible_relations)
                install_visible(cursor, visible, created, aborted)
                install_file_views(cursor, tenant, files, file_views, aborted)
                check()
                cursor.execute(plan.sql, dict(plan.parameters))
                columns = tuple(item[0] for item in cursor.description)

                def rows() -> Iterator[tuple[object, ...]]:
                    while True:
                        check()
                        item = cursor.fetchone()
                        if item is None:
                            break
                        yield tuple(encode_cell(cell) for cell in item)

                artifact = write_csv(
                    spec.data_dir,
                    tenant,
                    columns,
                    rows(),
                    max_rows=plan.max_rows,
                    max_bytes=max_bytes,
                )
                check()
                if artifact.truncated:
                    cursor.interrupt()
                check_bindings(tenant, files)
            finally:
                stop.set()
                # Never detach/refund a worker slot while native interruption
                # or cursor execution is still active.
                if controller_started:
                    controller.join()
                try:
                    cleanup_file_views(cursor, file_views)
                    cleanup_visible(cursor, created)
                finally:
                    cursor.close()
        check()
        if artifact is None:
            raise EngineUnavailable("export result unavailable")
        return artifact
    except BaseException as exc:
        if artifact is not None:
            discard_artifact(spec.data_dir, tenant, artifact)
        if isinstance(exc, (KeyboardInterrupt, SystemExit)):
            raise
        if isinstance(exc, (QueryCanceled, QueryTimeout)):
            raise
        if aborted():
            check()
        if isinstance(exc, duckdb.OutOfMemoryException):
            raise EngineUnavailable("export memory limit exceeded") from None
        raise EngineUnavailable("export execution failed") from None

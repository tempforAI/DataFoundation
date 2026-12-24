"""Testing-only probe for the actual production snapshot factory."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager

import duckdb

from datafoundation.engine.factory import SnapshotSpec, open_locked_snapshot


class EngineProbe:
    @staticmethod
    @contextmanager
    def locked(spec: SnapshotSpec) -> Iterator[duckdb.DuckDBPyConnection]:
        connection = open_locked_snapshot(spec)
        try:
            yield connection
        finally:
            connection.close()

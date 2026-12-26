"""Real locked engine P1-10 query I/O regression."""

from __future__ import annotations

import asyncio
from collections.abc import Iterator
from pathlib import Path
from uuid import UUID, uuid4

import pytest

from datafoundation.engine.async_query import AsyncSnapshotEngine, QueryContext
from datafoundation.engine.cache import CacheLimits, InstanceCache
from datafoundation.engine.factory import EngineUnavailable, SnapshotSpec
from datafoundation.engine.query import QueryCanceled, QueryRuntimeError, QueryTimeout
from datafoundation.engine.query_io import TemporaryVisible, encode_cell, wire_row

A, B = UUID(int=1), UUID(int=2)


@pytest.fixture
def runtime(tmp_path: Path) -> Iterator[tuple[InstanceCache, AsyncSnapshotEngine]]:
    ext = tmp_path / "extensions"
    ext.mkdir()
    cache = InstanceCache(CacheLimits(1024))
    for tenant in (A, B):
        (tmp_path / "files" / str(tenant)).mkdir(parents=True)
        cache.activate(SnapshotSpec(tmp_path, ext, tenant), 1)
    engine = AsyncSnapshotEngine(cache)
    try:
        yield cache, engine
    finally:
        engine.close()
        assert cache.close()


@pytest.mark.asyncio
@pytest.mark.security
@pytest.mark.req("07:E-01")
async def test_named_binding_visible_temporary_isolation_and_cleanup(
    runtime: tuple[InstanceCache, AsyncSnapshotEngine],
) -> None:
    cache, engine = runtime
    one = TemporaryVisible("__vis_0", (("east",), ("west",)))
    two = TemporaryVisible("__vis_0", (("north",),))

    async def call(
        tenant: UUID, rel: TemporaryVisible, param: str
    ) -> tuple[tuple[object, ...], ...]:
        result = await engine.query(
            QueryContext(tenant, 1, uuid4()),
            "SELECT k1 FROM __vis_0 WHERE k1=$region",
            {"region": param},
            max_rows=4,
            timeout_s=2,
            visible=(rel,),
            max_bytes=1000,
        )
        return tuple(tuple(row) for row in result.rows)

    results = await asyncio.gather(
        call(A, one, "east"), call(A, two, "north"), call(B, two, "east")
    )
    assert tuple(results) == ((("east",),), (("north",),), ())
    with cache.acquire(A, 1) as lease:
        assert lease.cursor.execute(
            "SELECT count(*) FROM duckdb_tables() WHERE table_name='__vis_0'"
        ).fetchone() == (0,)
    with pytest.raises(EngineUnavailable):
        await call(A, TemporaryVisible("__vis_0;DROP TABLE x", (("east",),)), "east")
    with pytest.raises(EngineUnavailable):
        await call(A, TemporaryVisible("__vis_0", (("east", "extra"), ("west",))), "east")
    assert cache.live_leases == 0


@pytest.mark.asyncio
@pytest.mark.req("07:E-01")
async def test_actual_wire_row_byte_bound_and_runtime_error(
    runtime: tuple[InstanceCache, AsyncSnapshotEngine],
) -> None:
    cache, engine = runtime
    result = await engine.query(
        QueryContext(A, 1, uuid4()),
        "SELECT repeat('x',20) FROM range(20)",
        max_rows=5,
        max_bytes=30,
        timeout_s=2,
    )
    assert len(result.rows) == 1 and result.truncated_by == "bytes" and result.bytes_returned <= 30
    result = await engine.query(
        QueryContext(A, 1, uuid4()),
        "SELECT i FROM range(20) t(i)",
        max_rows=2,
        max_bytes=100,
        timeout_s=2,
    )
    assert result.rows == ((0,), (1,)) and result.truncated_by == "rows"
    result = await engine.query(
        QueryContext(A, 1, uuid4()),
        "SELECT 9007199254740993::BIGINT, 1.23::DECIMAL(4,2), DATE '2026-01-01'",
        max_rows=1,
        max_bytes=100,
        timeout_s=2,
    )
    assert result.rows == (("9007199254740993", "1.23", "2026-01-01"),)
    assert result.types[0] == "BIGINT" and not result.truncated
    with pytest.raises(QueryRuntimeError):
        await engine.query(
            QueryContext(A, 1, uuid4()),
            "SELECT CAST('bad' AS INT)",
            max_rows=1,
            max_bytes=100,
            timeout_s=2,
        )
    assert cache.live_leases == 0


@pytest.mark.asyncio
@pytest.mark.security
@pytest.mark.req("08:S-06")
async def test_visible_cancel_timeout_and_budget_retained(
    runtime: tuple[InstanceCache, AsyncSnapshotEngine],
) -> None:
    cache, engine = runtime
    relation = TemporaryVisible("__vis_0", (("east",),))
    query = uuid4()
    task = asyncio.create_task(
        engine.query(
            QueryContext(A, 1, query),
            "SELECT sum(hash(i)) FROM range(100000000000) r(i), __vis_0",
            max_rows=1,
            max_bytes=100,
            timeout_s=10,
            visible=(relation,),
        )
    )
    for _ in range(100):
        if cache.live_leases:
            break
        await asyncio.sleep(0.01)
    assert cache.live_leases and cache.live_memory_mib >= 512
    assert not await engine.cancel(B, query)
    assert await engine.cancel(A, query)
    with pytest.raises(QueryCanceled):
        await task
    with pytest.raises(QueryTimeout):
        await engine.query(
            QueryContext(A, 1, uuid4()),
            "SELECT sum(hash(i)) FROM range(100000000000) r(i), __vis_0",
            max_rows=1,
            max_bytes=100,
            timeout_s=0.05,
            visible=(relation,),
        )
    assert (
        await engine.query(
            QueryContext(A, 1, uuid4()), "SELECT 1", max_rows=1, max_bytes=100, timeout_s=2
        )
    ).rows == ((1,),)
    assert cache.live_leases == 0


def test_nonfinite_and_unsupported_wire_values() -> None:
    from datetime import UTC, datetime
    from decimal import Decimal

    assert encode_cell(float("nan")) == "NaN"
    assert encode_cell(float("inf")) == "Infinity"
    assert encode_cell(-float("inf")) == "-Infinity"
    assert encode_cell(1.25) == 1.25 and encode_cell(42) == 42 and encode_cell(True) is True
    assert encode_cell(Decimal("1.230")) == "1.230"
    assert encode_cell(datetime(2026, 1, 1, tzinfo=UTC)) == "2026-01-01T00:00:00+00:00"
    assert encode_cell(A) == str(A)
    with pytest.raises(EngineUnavailable):
        encode_cell(b"secret")
    assert wire_row(("汉",))[1] == 7


def test_visible_relation_invalid_width_duplicate_bytes_and_cleanup() -> None:
    from typing import cast

    from datafoundation.engine.query_io import cleanup_visible, validate_visible

    for rels in (
        (TemporaryVisible("__vis_0", ()),),
        (TemporaryVisible("__vis_0", (("a", "b", "c", "d"),)),),
        (TemporaryVisible("__vis_0", (("a\x00",),)),),
        (TemporaryVisible("__vis_0", (("x",),)), TemporaryVisible("__vis_0", (("y",),))),
        (TemporaryVisible("__vis_0", (("x" * (16 * 1024 * 1024 + 1),),)),),
    ):
        with pytest.raises(EngineUnavailable):
            validate_visible(rels)
    import duckdb

    with pytest.raises(EngineUnavailable):
        cleanup_visible(cast(duckdb.DuckDBPyConnection, None), ["unsafe"])

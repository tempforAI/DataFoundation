"""True DuckDB worker CSV streaming and cancellation without console buffering."""

from __future__ import annotations

import threading
from datetime import UTC, datetime
from pathlib import Path
from uuid import uuid4

import pytest

from datafoundation.engine.factory import SnapshotSpec
from datafoundation.engine.query import QueryCanceled, QueryTimeout
from datafoundation.gateway.exports.execution import stream_worker_csv
from datafoundation.gateway.exports.files import discard_artifact, open_artifact
from datafoundation.gateway.rewrite import rewrite
from datafoundation.policy.decision import PolicyPrincipal


def _spec(root: Path) -> SnapshotSpec:
    tenant, job = uuid4(), uuid4()
    (root / "files" / str(tenant)).mkdir(parents=True)
    (root / "tmp" / "worker" / str(tenant)).mkdir(parents=True)
    ext = root / "extensions"
    ext.mkdir()
    return SnapshotSpec(root, ext, tenant, role="worker", job_id=job, memory_mib=256)


@pytest.mark.security
@pytest.mark.req("07:D-31")
def test_native_stream_exceeds_console_limit_and_cleans_worker_spill(tmp_path: Path) -> None:
    spec = _spec(tmp_path)
    p = PolicyPrincipal(spec.tenant_id, "member", "sql", uuid4())
    plan = rewrite(
        "SELECT n FROM range(22001) t(n)",
        {},
        p,
        (),
        datetime.now(UTC),
        purpose="export",
        max_rows=20001,
    )
    artifact = stream_worker_csv(spec, spec.tenant_id, plan, timeout_s=15)
    assert artifact.rows == 20001 and artifact.truncated
    with open_artifact(
        tmp_path, spec.tenant_id, artifact.relative, artifact.bytes, artifact.sha256
    ) as f:
        first = f.readline()
        assert first == b"\xef\xbb\xbfn\r\n"
        assert sum(1 for _ in f) == 20001
    assert list((tmp_path / "tmp" / "worker" / str(spec.tenant_id)).iterdir()) == []
    discard_artifact(tmp_path, spec.tenant_id, artifact)
    assert not (tmp_path / artifact.relative).exists()


@pytest.mark.security
@pytest.mark.req("15:V-27")
def test_native_stream_timeout_and_precancel_leave_no_artifact(tmp_path: Path) -> None:
    spec = _spec(tmp_path)
    p = PolicyPrincipal(spec.tenant_id, "member", "sql", uuid4())
    plan = rewrite(
        "SELECT sum(a.n+b.n) FROM range(100000) a(n) CROSS JOIN range(100000) b(n)",
        {},
        p,
        (),
        datetime.now(UTC),
        purpose="export",
    )
    signal = threading.Event()
    signal.set()
    with pytest.raises(QueryCanceled):
        stream_worker_csv(spec, spec.tenant_id, plan, cancel=signal)
    with pytest.raises(QueryTimeout):
        stream_worker_csv(spec, spec.tenant_id, plan, timeout_s=0.15)
    assert list((tmp_path / "tmp" / "worker" / str(spec.tenant_id)).iterdir()) == []
    assert not list(tmp_path.glob("incoming/*/exports/*.csv"))


@pytest.mark.security
@pytest.mark.req("07:D-31")
def test_worker_native_landed_parquet_export_masks_and_filters(tmp_path: Path) -> None:
    import hashlib
    from dataclasses import replace

    from datafoundation.connect.files.snapshot import Selection, land_confirmed
    from datafoundation.engine.factory import EngineUnavailable
    from datafoundation.engine.file_views import FileBinding, inspect_file, relative_file
    from datafoundation.gateway.rewrite import CatalogEntry
    from datafoundation.policy.decision import ColumnSpec, DatasetSpec, Grant

    spec = _spec(tmp_path)
    tenant, source, version, dataset = spec.tenant_id, uuid4(), uuid4(), uuid4()
    raw = b"id,region,phone\n1,east,13800001111\n2,west,13900002222\n"
    incoming = tmp_path / "incoming" / str(tenant)
    incoming.mkdir(parents=True)
    (incoming / f"{version}.upload").write_bytes(raw)
    landed = land_confirmed(
        replace(spec, job_id=uuid4()),
        source,
        version,
        size=len(raw),
        sha256=hashlib.sha256(raw).hexdigest(),
        selections=(Selection("orders"),),
    )
    assert len(landed) == 1
    relative = relative_file(tenant, source, version, "orders")
    binding = FileBinding(
        tmp_path, tenant, source, version, dataset, "orders", inspect_file(tmp_path, relative)
    )
    columns = (
        ColumnSpec(uuid4(), "id", "id", "BIGINT", "public"),
        ColumnSpec(uuid4(), "region", "region", "VARCHAR", "internal"),
        ColumnSpec(uuid4(), "phone", "phone", "VARCHAR", "masked", mask_fn="mask_phone"),
    )
    ds = DatasetSpec(tenant, dataset, "raw", "orders", "lake", columns)
    member = uuid4()
    principal = PolicyPrincipal(tenant, "member", "sql", member)
    grant = Grant(
        tenant,
        uuid4(),
        "member",
        str(member),
        "dataset",
        str(dataset),
        frozenset({"discover", "query", "export"}),
        row_filter={"col": str(columns[1].id), "op": "eq", "value": "east"},
    )
    plan = rewrite(
        "SELECT id,phone FROM raw.orders",
        {"raw.orders": CatalogEntry(ds, ("temp", "main", binding.name))},
        principal,
        (grant,),
        datetime.now(UTC),
        purpose="export",
    )
    artifact = stream_worker_csv(spec, tenant, plan, files=(binding,))
    with open_artifact(tmp_path, tenant, artifact.relative, artifact.bytes, artifact.sha256) as f:
        assert f.read() == b"\xef\xbb\xbfid,phone\r\n1,138****1111\r\n"
    assert artifact.rows == 1
    with pytest.raises(EngineUnavailable):
        stream_worker_csv(spec, tenant, plan, files=(replace(binding, tenant=uuid4()),))


@pytest.mark.security
@pytest.mark.req("15:V-23")
def test_row_memory_bound_and_whitespace_formula_cleanup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from datafoundation.gateway.exports import files as artifact_files

    assert artifact_files.safe_cell("  =1+2") == "'  =1+2"
    assert artifact_files.safe_cell(" \ufeff@foo") == "' \ufeff@foo"
    tenant = uuid4()
    monkeypatch.setattr(artifact_files, "MAX_ROW_CHARS", 16)
    with pytest.raises(artifact_files.ExportFileError):
        artifact_files.write_csv(tmp_path, tenant, ["a"], [("x" * 17,)])
    assert not list(tmp_path.glob("incoming/*/exports/*.csv"))


@pytest.mark.security
@pytest.mark.req("15:V-27")
def test_worker_xlsx_format_limit_and_native_timeout(tmp_path: Path) -> None:
    from zipfile import ZipFile

    from datafoundation.engine.query import QueryResourceExceeded

    spec = _spec(tmp_path)
    p = PolicyPrincipal(spec.tenant_id, "member", "sql", uuid4())
    calc = rewrite(
        "SELECT n FROM range(22001) t(n)",
        {},
        p,
        (),
        datetime.now(UTC),
        purpose="export",
        max_rows=20001,
    )
    artifact = stream_worker_csv(spec, spec.tenant_id, calc, format="xlsx", timeout_s=15)
    assert artifact.rows == 20001 and artifact.truncated_by == "rows"
    with open_artifact(
        tmp_path, spec.tenant_id, artifact.relative, artifact.bytes, artifact.sha256
    ) as stream:
        with ZipFile(stream) as book:
            assert book.read("xl/worksheets/sheet1.xml").count(b"<row r=") == 20002
    discard_artifact(tmp_path, spec.tenant_id, artifact)
    oversized = rewrite(
        f"SELECT '{'x' * 32768}' AS text",  # noqa: S608
        {},
        p,
        (),
        datetime.now(UTC),
        purpose="export",
    )
    with pytest.raises(QueryResourceExceeded):
        stream_worker_csv(spec, spec.tenant_id, oversized, format="xlsx")
    costly = rewrite(
        "SELECT sum(a.n+b.n) FROM range(100000) a(n) CROSS JOIN range(100000) b(n)",
        {},
        p,
        (),
        datetime.now(UTC),
        purpose="export",
    )
    with pytest.raises(QueryTimeout):
        stream_worker_csv(spec, spec.tenant_id, costly, format="xlsx", timeout_s=0.15)
    assert not list(tmp_path.glob("incoming/*/exports/*.xlsx"))
    assert list((tmp_path / "tmp" / "worker" / str(spec.tenant_id)).iterdir()) == []

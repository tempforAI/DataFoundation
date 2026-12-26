"""Pure typed plan and real rewrite metadata binding; no execution or IPC."""

from dataclasses import replace
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from uuid import UUID

import pytest

from datafoundation.engine.async_query import AsyncSnapshotEngine
from datafoundation.engine.cache import CacheLimits, InstanceCache
from datafoundation.engine.file_views import FileBinding, FileIdentity
from datafoundation.engine.host_control import ExecuteRef
from datafoundation.engine.host_plan import HostLayout, HostSlot
from datafoundation.engine.host_query_plan import (
    MAX_PLAN_BYTES,
    PLAN_HEADER_BYTES,
    FileRef,
    PlanProtocolError,
    QueryPlan,
    VisibleRef,
    decode_plan,
    encode_plan,
    payload_size,
    require_expected_context,
)
from datafoundation.engine.runtime import ServerSnapshotRuntime
from datafoundation.gateway.host_query_plan import bind_rewritten
from datafoundation.gateway.registry import MountedDataset, TrustedCatalogRegistry
from datafoundation.gateway.rewrite import CatalogEntry, rewrite
from datafoundation.policy.decision import ColumnSpec, DatasetSpec, Grant, PolicyPrincipal


def u(number: int) -> UUID:
    return UUID(int=number)


REF = ExecuteRef(u(1), u(2), u(3), 1)
FILE = FileRef(u(4), u(5), u(6), "orders", 1, 2, 100, 3, 4)
SLOT = HostSlot(shared_index=0)


def test_opaque_typed_plan_roundtrip_and_header_bound() -> None:
    plan = QueryPlan(
        REF,
        SLOT,
        7,
        8,
        9,
        "SELECT id FROM trusted_snapshot",
        (("df_p_0", "east"), ("df_p_1", 2**64), ("df_p_2", Decimal("1.20"))),
        (FILE,),
        (VisibleRef("__vis_0", (("a",), ("b",))),),
        20,
        3,
        2048,
    )
    packet = encode_plan(plan)
    assert payload_size(packet[:PLAN_HEADER_BYTES]) == len(packet) - PLAN_HEADER_BYTES
    parsed = decode_plan(packet)
    assert parsed == plan
    assert type(parsed.params[2][1]) is Decimal
    assert parsed.params[2][1].as_tuple() == Decimal("1.20").as_tuple()
    assert parsed.reference.generation == 1 and parsed.host_generation == 7
    require_expected_context(
        parsed, reference=REF, slot=SLOT, host_generation=7, authz_version=8, policy_version=9
    )
    with pytest.raises(PlanProtocolError):
        require_expected_context(
            parsed, reference=REF, slot=SLOT, host_generation=8, authz_version=8, policy_version=9
        )
    assert "trusted_snapshot" not in repr(plan)
    assert "east" not in repr(plan)
    with pytest.raises(PlanProtocolError):
        payload_size(b"DFP1" + (MAX_PLAN_BYTES + 1).to_bytes(4, "big"))
    with pytest.raises(PlanProtocolError):
        decode_plan(packet[:-1])


def test_actual_gateway_rewrite_with_registered_file_metadata(tmp_path: Path) -> None:
    tenant, user, dataset_id = REF.tenant_id, u(7), FILE.dataset
    now = datetime(2026, 12, 24, tzinfo=UTC)
    cols = (
        ColumnSpec(u(10), "id", "id", "INTEGER", "public"),
        ColumnSpec(u(11), "region", "region", "VARCHAR", "internal"),
    )
    ds = DatasetSpec(tenant, dataset_id, "raw", "orders", "lake", cols)
    principal = PolicyPrincipal(tenant, "member", "sql", user, authz_version=8, policy_version=9)
    grant = Grant(
        tenant,
        u(20),
        "member",
        str(user),
        "dataset",
        str(dataset_id),
        frozenset({"query"}),
        row_filter={"col": str(cols[1].id), "op": "eq", "value": "east"},
    )
    # Synthetic file metadata, no actual file creation, native mount or query.
    # Parent's real registry verifies tenant/physical mapping on publication.
    binding = FileBinding(
        tmp_path,
        tenant,
        FILE.source,
        FILE.version,
        dataset_id,
        FILE.name,
        FileIdentity(FILE.device, FILE.inode, FILE.size, FILE.mtime_ns, FILE.ctime_ns),
    )
    cache = InstanceCache(CacheLimits(512))
    runtime = ServerSnapshotRuntime(tmp_path, tmp_path, cache, AsyncSnapshotEngine(cache))
    registry = TrustedCatalogRegistry(runtime)
    entry = CatalogEntry(ds, ("temp", "main", binding.name))
    try:
        registry.publish(tenant, 1, {"raw.orders": MountedDataset(entry, now, file=binding)})
        mounted = registry.snapshot(tenant)
        real = rewrite(
            "SELECT id FROM raw.orders",
            {"raw.orders": entry},
            principal,
            (grant,),
            now,
            max_rows=20,
        )
        assert real.parameters == {"df_p_0": "east"}
        result = bind_rewritten(
            real,
            principal,
            registry,
            mounted,
            reference=REF,
            layout=HostLayout(1),
            slot=SLOT,
            host_generation=7,
            timeout_s=5,
            max_result_bytes=4096,
        )
        assert decode_plan(result.packet) == result.plan
        assert result.plan.files == (FILE,)
        assert result.plan.params == (("df_p_0", "east"),)
        assert result.plan.policy_version == 9 and result.plan.authz_version == 8
        assert result.output_masks == real.output_masks
        assert str(tmp_path).encode() not in result.packet
        registry.publish(tenant, 2, {"raw.orders": MountedDataset(entry, now, file=binding)})
        with pytest.raises(PlanProtocolError):
            bind_rewritten(
                real,
                principal,
                registry,
                mounted,
                reference=REF,
                layout=HostLayout(1),
                slot=SLOT,
                host_generation=7,
                timeout_s=5,
                max_result_bytes=4096,
            )
        # Different tenant and generation cannot be paired with prior metadata.
        with pytest.raises(PlanProtocolError):
            bind_rewritten(
                real,
                principal,
                registry,
                registry.snapshot(tenant),
                reference=replace(REF, tenant_id=u(99), generation=2),
                layout=HostLayout(1),
                slot=SLOT,
                host_generation=7,
                timeout_s=5,
                max_result_bytes=4096,
            )
    finally:
        runtime.close()

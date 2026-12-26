"""Finite synthetic success probe across one fixed spawned child.

This is test-only framing for the single known integer result, not a product
result transport or Arrow substitute. The only inbound bytes are the actual
parent's already rewritten query plan over a private inherited socket.
"""

from __future__ import annotations

import hashlib
import multiprocessing
import os
import socket
import struct
from pathlib import Path
from uuid import UUID, uuid4

from datafoundation.engine.async_query import AsyncSnapshotEngine
from datafoundation.engine.cache import CacheLimits, InstanceCache
from datafoundation.engine.factory import SnapshotSpec
from datafoundation.engine.file_views import FileBinding, FileIdentity, check_bindings
from datafoundation.engine.host_control import ExecuteRef
from datafoundation.engine.host_plan import HostLayout, HostSlot
from datafoundation.engine.host_query_plan import (
    PLAN_HEADER_BYTES,
    FileRef,
    decode_plan,
    payload_size,
    require_expected_context,
)
from datafoundation.engine.query import read_bounded
from datafoundation.engine.query_io import TemporaryVisible
from datafoundation.engine.runtime import ServerSnapshotRuntime
from datafoundation.gateway.host_query_plan import bind_rewritten
from datafoundation.gateway.registry import MountedDataset, TrustedCatalogRegistry
from datafoundation.gateway.rewrite import CatalogEntry, rewrite
from datafoundation.policy.decision import Grant, PolicyPrincipal
from tests.gateway.test_file_publisher import DS, NOW, TENANT, file_snapshot  # noqa: F401

# The child emits only this small fixture's single scalar and native count.
_TEST_RESULT = struct.Struct(">IIq")
_HOST_GENERATION = 7
_SLOT = HostSlot(shared_index=0)


def _exact(sock: socket.socket, count: int) -> bytes:
    data = bytearray()
    while len(data) < count:
        chunk = sock.recv(min(64 * 1024, count - len(data)))
        if not chunk:
            raise RuntimeError("synthetic probe closed early")
        data.extend(chunk)
    return bytes(data)


def _child(
    channel: socket.socket,
    root: Path,
    extension_dir: Path,
    expected: ExecuteRef,
    expected_file: FileRef,
    digest: bytes,
) -> None:
    """Fixed spawn target; bootstrap arguments come from trusted test parent."""
    with channel:
        channel.settimeout(10)
        header = _exact(channel, PLAN_HEADER_BYTES)
        packet = header + _exact(channel, payload_size(header))
        if hashlib.sha256(packet).digest() != digest:
            raise RuntimeError("synthetic plan correlation failed")
        plan = decode_plan(packet)
        require_expected_context(
            plan,
            reference=expected,
            slot=_SLOT,
            host_generation=_HOST_GENERATION,
            authz_version=8,
            policy_version=9,
        )
        HostLayout(1).require_owns(_SLOT, plan.reference.tenant_id)
        if plan.files != (expected_file,):
            raise RuntimeError("synthetic mount binding mismatch")
        f = plan.files[0]
        binding = FileBinding(
            root,
            plan.reference.tenant_id,
            f.source,
            f.version,
            f.dataset,
            f.name,
            FileIdentity(f.device, f.inode, f.size, f.mtime_ns, f.ctime_ns),
        )
        check_bindings(expected.tenant_id, (binding,))
        cache = InstanceCache(CacheLimits(512))
        try:
            # Locally activated expected generation, not packet-supplied path.
            cache.activate(
                SnapshotSpec(root, extension_dir, expected.tenant_id), expected.generation
            )
            rows = read_bounded(
                cache,
                expected.tenant_id,
                expected.generation,
                plan.sql,
                dict(plan.params),
                max_rows=plan.max_rows,
                timeout_s=plan.timeout_s,
                max_bytes=plan.max_result_bytes,
                visible=tuple(TemporaryVisible(v.name, v.keys) for v in plan.visible),
                files=(binding,),
            )
            if rows.rows != ((1,),) or rows.truncated_by is not None:
                raise RuntimeError("unexpected synthetic bounded result")
            value = rows.rows[0][0]
            if type(value) is not int:
                raise RuntimeError("unexpected synthetic scalar type")
        finally:
            if not cache.close():
                raise RuntimeError("synthetic child engine did not close")
        channel.sendall(_TEST_RESULT.pack(os.getpid(), len(rows.rows), value))


def test_actual_parent_rewrite_private_spawn_child_file_query(
    file_snapshot: tuple[Path, Path, FileBinding],  # noqa: F811 -- fixture imported above
) -> None:
    root, ext, binding = file_snapshot
    principal = PolicyPrincipal(
        TENANT, "member", "sql", UUID(int=15), authz_version=8, policy_version=9
    )
    grant = Grant(
        TENANT,
        UUID(int=20),
        "member",
        str(principal.user_id),
        "dataset",
        str(DS.id),
        frozenset({"query"}),
        row_filter={"col": str(DS.columns[1].id), "op": "eq", "value": "east"},
    )
    cache = InstanceCache(CacheLimits(512))
    runtime = ServerSnapshotRuntime(root, ext, cache, AsyncSnapshotEngine(cache))
    registry = TrustedCatalogRegistry(runtime)
    entry = CatalogEntry(DS, ("temp", "main", binding.name))
    ref = ExecuteRef(uuid4(), TENANT, uuid4(), 1)
    try:
        check_bindings(TENANT, (binding,))
        registry.publish(TENANT, 1, {"raw.orders": MountedDataset(entry, NOW, file=binding)})
        mounted = registry.snapshot(TENANT)
        rewritten = rewrite(
            "SELECT id FROM raw.orders",
            {"raw.orders": entry},
            principal,
            (grant,),
            NOW,
            max_rows=20,
        )
        bound = bind_rewritten(
            rewritten,
            principal,
            registry,
            mounted,
            reference=ref,
            layout=HostLayout(1),
            slot=_SLOT,
            host_generation=_HOST_GENERATION,
            timeout_s=3,
            max_result_bytes=128,
        )
        assert registry.current(TENANT, ref.generation)
        # Existing safe native path provides independent known-result control.
        control = read_bounded(
            cache,
            TENANT,
            ref.generation,
            rewritten.sql,
            rewritten.parameters,
            max_rows=rewritten.max_rows,
            timeout_s=3,
            max_bytes=128,
            files=(binding,),
        )
        assert control.rows == ((1,),) and control.truncated_by is None
    finally:
        assert runtime.close()

    original_children = {p.pid for p in multiprocessing.active_children()}
    parent, child = socket.socketpair()
    process = multiprocessing.get_context("spawn").Process(
        target=_child,
        args=(child, root, ext, ref, bound.plan.files[0], hashlib.sha256(bound.packet).digest()),
    )
    try:
        with parent:
            parent.settimeout(15)
            process.start()
            child.close()
            parent.sendall(bound.packet)
            child_pid, count, value = _TEST_RESULT.unpack(_exact(parent, _TEST_RESULT.size))
            assert child_pid == process.pid and child_pid != os.getpid()
            assert count == len(control.rows) == 1 and value == control.rows[0][0]
        process.join(10)
        assert process.exitcode == 0
    finally:
        child.close()
        if process.pid is not None:
            if process.is_alive():
                process.terminate()
                process.join(5)
            if process.is_alive():
                process.kill()
                process.join(5)
            process.close()
    assert {p.pid for p in multiprocessing.active_children()} == original_children
    print(
        f"synthetic parent={os.getpid()} child={child_pid} rows={count} scalar={value} "
        f"children_before={len(original_children)} "
        f"children_after={len(multiprocessing.active_children())}"
    )

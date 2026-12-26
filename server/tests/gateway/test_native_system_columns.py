"""Narrow synthetic rewrite only; no native mount or production authorization."""

from dataclasses import replace
from datetime import UTC, datetime
from uuid import UUID

import pytest

from datafoundation.gateway.rewrite import CatalogEntry, GatewayError, rewrite
from datafoundation.policy.decision import ColumnSpec, DatasetSpec, PolicyPrincipal
from datafoundation.policy.native_system import (
    NativeSystemIdentity,
    NativeSystemMountWitness,
    parse_persisted_native,
)

_TENANT = UUID(int=1)
_DATASET = UUID(int=2)
_USER = UUID(int=3)
_NOW = datetime(2026, 12, 25, tzinfo=UTC)


def _identity() -> NativeSystemIdentity:
    found = parse_persisted_native(
        _TENANT,
        _DATASET,
        "orders",
        '{"native_identity":{"schema_id":1,"table_id":2,'
        '"table_uuid":"00000000-0000-0000-0000-000000000004"}}',
        7,
    )
    assert found is not None
    return found


_IDENTITY = _identity()
_COLS = (
    ColumnSpec(UUID(int=10), "id", "id", "BIGINT", "public"),
    ColumnSpec(
        UUID(int=11), "_df_loaded_at", "_df_loaded_at", "TIMESTAMPTZ", "secret", is_system=True
    ),
    ColumnSpec(UUID(int=12), "_df_run_id", "_df_run_id", "UUID", "secret", is_system=True),
)
_DS = DatasetSpec(
    _TENANT, _DATASET, "raw", "orders", "lake", _COLS, native_system_identity=_IDENTITY
)
_ENTRY = CatalogEntry(
    _DS, ("lake", "raw", "orders"), native_system_mount=NativeSystemMountWitness(_IDENTITY, 1)
)
_OWNER = PolicyPrincipal(_TENANT, "member", "sql", _USER, account_role="owner")


def _plan(sql: str, *, p: PolicyPrincipal = _OWNER, entry: CatalogEntry = _ENTRY) -> str:
    return rewrite(sql, {"raw.orders": entry}, p, (), _NOW).sql


def test_owner_explicit_fixed_column_and_default_projection() -> None:
    assert "_df_run_id" in _plan("SELECT _df_run_id FROM raw.orders")
    assert "_df_loaded_at" in _plan("SELECT o._df_loaded_at FROM raw.orders AS o")
    assert "_df_" not in _plan("SELECT * FROM raw.orders")
    assert "_df_" not in _plan("SELECT count(*) FROM raw.orders")


@pytest.mark.parametrize(
    "query",
    [
        "SELECT *, _df_run_id FROM raw.orders",
        "WITH q AS (SELECT _df_run_id FROM raw.orders) SELECT * FROM q",
        "SELECT _df_run_id FROM raw.orders UNION ALL SELECT _df_run_id FROM raw.orders",
    ],
)
def test_unproved_projection_shapes_are_denied(query: str) -> None:
    with pytest.raises(GatewayError, match="column_not_found"):
        _plan(query)


def test_agent_and_unproved_mount() -> None:
    agent = replace(_OWNER, channel="agent")
    assert "_df_" not in _plan("SELECT * FROM raw.orders", p=agent)
    with pytest.raises(GatewayError, match="column_not_found"):
        _plan("SELECT _df_run_id FROM raw.orders", p=agent)
    with pytest.raises(GatewayError, match="policy_error"):
        _plan("SELECT id FROM raw.orders", entry=replace(_ENTRY, native_system_mount=None))
    stale = replace(_IDENTITY, snapshot_id=8)
    with pytest.raises(GatewayError, match="policy_error"):
        _plan(
            "SELECT id FROM raw.orders",
            entry=replace(_ENTRY, native_system_mount=NativeSystemMountWitness(stale, 1)),
        )


def test_removed_tombstone_and_unknown_system_shape() -> None:
    retired = ColumnSpec(
        UUID(int=13),
        f"_df_retired_{UUID(int=13).hex}",
        "old",
        "BIGINT",
        "secret",
        removed=True,
        is_system=True,
    )
    entry = replace(_ENTRY, dataset=replace(_DS, columns=(*_COLS, retired)))
    assert "_df_" not in _plan("SELECT * FROM raw.orders", entry=entry)
    unknown = ColumnSpec(
        UUID(int=14), "_df_deleted", "_df_deleted", "BOOLEAN", "secret", is_system=True
    )
    with pytest.raises(GatewayError, match="policy_error"):
        _plan(
            "SELECT id FROM raw.orders",
            entry=replace(_ENTRY, dataset=replace(_DS, columns=(*_COLS, unknown))),
        )

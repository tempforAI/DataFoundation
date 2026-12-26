"""Current policy and immutable definition controls, no source/lake IO."""

from collections.abc import Mapping
from dataclasses import replace
from datetime import UTC, datetime
from uuid import UUID

import pytest

from datafoundation.gateway.rewrite import CatalogEntry
from datafoundation.pipeline.sync_definition import (
    SyncDefinition,
    SyncDefinitionInvalid,
    prepare_definition,
)
from datafoundation.policy.decision import (
    ColumnSpec,
    DatasetSpec,
    Grant,
    PolicyError,
    PolicyPrincipal,
)

TENANT = UUID(int=1)
SOURCE = UUID(int=2)
OWNER = UUID(int=3)
A, B, C = UUID(int=4), UUID(int=5), UUID(int=6)
NOW = datetime(2026, 1, 1, tzinfo=UTC)
ENTRY = CatalogEntry(
    DatasetSpec(
        TENANT,
        SOURCE,
        "raw",
        "orders",
        "federated",
        (
            ColumnSpec(A, "id", "native_id", "BIGINT", "public"),
            ColumnSpec(
                B, "amount", "native_amount", "DECIMAL(12,2)", "internal", semantic_type="money"
            ),
            ColumnSpec(C, "_df_run_id", "_df_run_id", "UUID", "internal"),
        ),
    ),
    ("src_1", "sales", "orders"),
)
PRINCIPAL = PolicyPrincipal(TENANT, "member", "web", user_id=OWNER, account_role="owner")
FEATURES = frozenset({"df.pipeline.manage"})
GEN = "a" * 64


def define(
    raw: Mapping[str, object],
    *,
    entry: CatalogEntry = ENTRY,
    owner: PolicyPrincipal = PRINCIPAL,
    features: frozenset[str] = FEATURES,
    grants: tuple[Grant, ...] = (),
    eligible: frozenset[UUID] = frozenset({A, B}),
    generation: str = GEN,
) -> SyncDefinition:
    return prepare_definition(
        raw,
        entry=entry,
        owner=owner,
        features=features,
        grants=grants,
        now=NOW,
        eligible_columns=eligible,
        source_generation=generation,
    )


def test_wildcard_fresh_approved_business_columns_and_digest() -> None:
    draft = {"target_name": "orders", "mode": "full"}
    valid = define(draft)
    assert [x.source_id for x in valid.columns] == [A, B]
    assert valid.columns[1].sensitivity == "internal"
    assert valid.columns[1].semantic_type == "money"
    assert valid.digest() == define(draft).digest()
    assert valid.digest() != define(draft, generation="b" * 64).digest()
    with pytest.raises(SyncDefinitionInvalid):
        define(draft, eligible=frozenset({A}))
    new = replace(
        ENTRY,
        dataset=replace(
            ENTRY.dataset,
            columns=(
                *ENTRY.dataset.columns,
                ColumnSpec(UUID(int=7), "other", "other", "VARCHAR", "masked"),
            ),
        ),
    )
    with pytest.raises(SyncDefinitionInvalid):
        define(draft, entry=new)
    malformed = replace(
        ENTRY,
        dataset=replace(
            ENTRY.dataset,
            columns=(
                *ENTRY.dataset.columns,
                ColumnSpec(UUID(int=7), "_unexpected", "other", "VARCHAR", "public"),
            ),
        ),
    )
    with pytest.raises(SyncDefinitionInvalid):
        define(draft, entry=malformed)


def test_merge_source_cursor_and_target_primary_key_are_distinct() -> None:
    draft: dict[str, object] = {
        "target_name": "target",
        "mode": "merge",
        "columns": [
            {"source": "id", "target": "business_key"},
            {"source": "amount", "target": "total", "type": "decimal(18,4)"},
        ],
        "primary_key": ["business_key"],
        "cursor": {"column": "id", "initial_value": 0, "lookback": 10},
    }
    valid = define(draft)
    assert valid.cursor_source_id == A and valid.primary_key == ("business_key",)
    assert valid.columns[1].engine_type == "DECIMAL(18,4)"
    assert valid.initial_window is not None and valid.initial_window.operator == ">="
    with pytest.raises(SyncDefinitionInvalid):
        define({**draft, "primary_key": ["id"]})
    with pytest.raises(SyncDefinitionInvalid):
        define({**draft, "columns": [{"source": "amount", "target": "business_key"}]})
    with pytest.raises(SyncDefinitionInvalid):
        define({**draft, "columns": [{"source": "id", "target": "business_key", "type": "float"}]})
    with pytest.raises(SyncDefinitionInvalid):
        define({**draft, "columns": [{"source": "id", "target": "business_key", "type": None}]})


def test_source_permission_is_current_full_rows_and_unmasked() -> None:
    p = replace(PRINCIPAL, account_role="member")
    draft = {"target_name": "orders", "mode": "full"}
    broad = Grant(
        TENANT,
        UUID(int=10),
        "everyone",
        None,
        "dataset",
        str(SOURCE),
        frozenset({"query"}),
        column_default="visible",
    )
    assert define(draft, owner=p, grants=(broad,)).source_id == SOURCE
    with pytest.raises(PolicyError):
        define(
            draft,
            owner=p,
            grants=(replace(broad, row_filter={"col": str(A), "op": "eq", "value": 1}),),
        )
    with pytest.raises(PolicyError):
        define(draft, owner=p, grants=(replace(broad, column_rules={str(B): "mask"}),))
    with pytest.raises(SyncDefinitionInvalid, match="permission_denied"):
        define(draft, features=frozenset())
    with pytest.raises(SyncDefinitionInvalid, match="permission_denied"):
        define(draft, owner=replace(PRINCIPAL, tenant_id=UUID(int=20)))


@pytest.mark.parametrize(
    "changes",
    [
        {"target_name": "raw.orders"},
        {"target_name": "df_orders"},
        {"filter": "id = 1"},
        {"delete_detection": {"mode": "key_scan"}},
        {"schedule": {"type": "cron", "cron": "0 * * * *"}},
        {"chunk_rows": True},
        {"timeout_seconds": 43201},
        {"mode": "incremental", "cursor": {"column": "id", "initial_value": 0, "lookback": 0}},
        {"columns": [{"source": "id", "target": "a"}, {"source": "id", "target": "b"}]},
        {"columns": [{"source": "amount", "target": "total", "type": "decimal(8,2)"}]},
    ],
)
def test_reject_unproven_shape_without_partial_success(changes: dict[str, object]) -> None:
    with pytest.raises(SyncDefinitionInvalid):
        define({"target_name": "orders", "mode": "full", **changes})


def test_required_filter_or_unsupported_source_never_becomes_unrestricted() -> None:
    draft = {"target_name": "orders", "mode": "full"}
    with pytest.raises(SyncDefinitionInvalid):
        define(draft, entry=replace(ENTRY, required_filters=("id",)))
    with pytest.raises(SyncDefinitionInvalid):
        define(draft, entry=replace(ENTRY, dataset=replace(ENTRY.dataset, kind="api")))

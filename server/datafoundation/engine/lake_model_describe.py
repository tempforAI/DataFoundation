"""Actual output schema witness on a locked read-only lake, no row execution."""

from __future__ import annotations

from dataclasses import dataclass

import duckdb

from datafoundation.pipeline.model_graph import ModelGraphInvalid
from datafoundation.pipeline.model_projection import DirectModelPlan, DirectOutput

from .lake_sync_append import _native_type


@dataclass(frozen=True)
class DescribedDirectOutput:
    column: DirectOutput
    actual_type: str


def _current(con: duckdb.DuckDBPyConnection, plan: DirectModelPlan) -> None:
    target = plan.target
    if (
        type(con) is not duckdb.DuckDBPyConnection
        or con.execute(
            "SELECT current_setting('lock_configuration'),current_setting('enable_external_access')"
        ).fetchone()
        != (True, False)
        or con.execute(
            "SELECT database_name,readonly FROM duckdb_databases() WHERE type='ducklake'"
        ).fetchall()
        != [("lake", True)]
        or con.execute("SELECT max(snapshot_id) FROM ducklake_snapshots('lake')").fetchone()
        != (plan.snapshot_id,)
        or con.execute(
            "SELECT schema_name,table_name FROM duckdb_tables() WHERE database_name='lake' "
            "AND table_name=?",
            [target.name],
        ).fetchall()
        != [("raw", target.name)]
        or con.execute(
            "SELECT schema_id,table_id,table_uuid FROM ducklake_table_info('lake') "
            "WHERE table_name=?",
            [target.name],
        ).fetchall()
        != [(target.schema_id, target.table_id, target.table_uuid)]
    ):
        raise ModelGraphInvalid("model_source_forbidden")


def describe_direct_model(
    con: duckdb.DuckDBPyConnection, plan: DirectModelPlan
) -> tuple[DescribedDirectOutput, ...]:
    """DESCRIBE only the real gateway rewrite. No SELECT result is read."""
    if (
        type(plan) is not DirectModelPlan
        or plan.rewritten.max_rows != 1
        or plan.rewritten.visible_relations
        or any(plan.rewritten.output_masks)
    ):
        raise ModelGraphInvalid("model_source_forbidden")
    _current(con, plan)
    try:
        rows = con.execute(
            "DESCRIBE " + plan.rewritten.sql, dict(plan.rewritten.parameters)
        ).fetchall()
        if tuple((row[0], row[1]) for row in rows) != tuple(
            (column.name, _native_type(column.engine_type)) for column in plan.columns
        ):
            raise ModelGraphInvalid("model_schema_incompatible")
        result = tuple(
            DescribedDirectOutput(column, row[1])
            for column, row in zip(plan.columns, rows, strict=True)
        )
        _current(con, plan)
        return result
    except (duckdb.Error, TypeError, ValueError, IndexError):
        raise ModelGraphInvalid("model_schema_incompatible") from None
